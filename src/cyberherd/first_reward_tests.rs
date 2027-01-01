//! CAS #92 rehearsal only. No production schema, invitation transport,
//! payment authority, endpoint, public event or change to the frozen plan.
use super::{Fixture, approved, key, policy, profile, terms, test_event};
use crate::{
    cashu::treasury::PROJECT_MINT_ORIGIN,
    cyberherd::{
        http_auth,
        membership::Roster,
        private_reward::PrivateDestination,
        rewards::{Preparation, Skip, StoredPlan},
    },
    nostr_event::VerifiedEvent,
};
use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use bitcoin::bech32::{Bech32, Hrp};
use cashu::nuts::nut18::PaymentRequest;
use serde_json::json;
use sha2::{Digest, Sha256};
use sqlx::{Row, SqlitePool};
use uuid::Uuid;

const SELECT: &str = "/api/v1/cyberherd/me/rewards";
const CLAIM: &str = "/fixture/claim";

// The independent, earmarked one-sat funding receipt in this fixture is
// a hypothesis. Never derive this amount or authority from the skip row.
const TABLES: &str = "
CREATE TABLE fixture_funding (
    source TEXT PRIMARY KEY, plan_hash TEXT NOT NULL, member TEXT NOT NULL,
    sats INTEGER NOT NULL CHECK(sats=1), UNIQUE(plan_hash,member)
);
CREATE TABLE fixture_hold (
    operation TEXT PRIMARY KEY, source TEXT UNIQUE NOT NULL REFERENCES fixture_funding(source),
    owner TEXT NOT NULL, feed TEXT NOT NULL, member TEXT NOT NULL,
    head TEXT NOT NULL, challenge TEXT UNIQUE NOT NULL, deadline INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('held','uncertain','settled')),
    route TEXT, receipt TEXT UNIQUE,
    UNIQUE(owner,feed,member),
    FOREIGN KEY(owner,feed) REFERENCES reward_plans(owner,request_id),
    CHECK((state='held')=(route IS NULL)), CHECK((state='settled')=(receipt IS NOT NULL))
);
";

async fn open(f: &Fixture) -> Result<SqlitePool> {
    crate::sqlite::connect_existing_durable(&f.url, 3).await
}

async fn plan(f: &Fixture, address: Option<&str>) -> Result<StoredPlan> {
    // One unusable route, one recipient outage, one working external wallet.
    f.store
        .remember_profile(&f.owner, &profile(2, f.now, address))
        .await?;
    f.store
        .record_reward_profile_read(&f.owner, &key(2), true, f.now)
        .await?;
    let reads = f.reads().await;
    let recipients = [(key(3), None), (key(4), Some(terms("member4@example.com")))].into();
    let frozen = f
        .store
        .freeze_reward_plan(
            &f.owner,
            f.id,
            Preparation {
                policy: &policy(),
                allowance: Some(&f.allowance().await),
                profiles: &reads,
                recipients: &recipients,
                now: f.now,
            },
        )
        .await?;
    let row = |n| {
        frozen
            .plan
            .rows
            .iter()
            .find(|r| r.pubkey == key(n))
            .unwrap()
    };
    assert_eq!(row(2).skip, Some(Skip::NoAddress));
    assert_eq!((row(2).gross_sats, row(2).net_sats), (0, 0));
    assert_eq!(row(3).skip, Some(Skip::RecipientUnavailable));
    assert!(row(3).gross_sats > 0 && row(3).net_sats == 0);
    assert!(row(4).skip.is_none() && row(4).recipient.is_some());
    assert_eq!(row(4).gross_sats, frozen.plan.reserved_sats);
    let reservation = f
        .core
        .reserve_reward(
            &f.root_policy,
            frozen.plan.epoch,
            f.id,
            &frozen.hash,
            frozen.plan.reserved_sats,
        )
        .await?;
    f.store
        .attach_reward_reservation(&f.owner, &approved(reservation).await)
        .await
}

struct Hold {
    member: String,
    operation: String,
    challenge: String,
    deadline: i64,
}

async fn record(f: &Fixture, pool: &SqlitePool, member: &str) -> Result<Hold> {
    let frozen = f
        .store
        .reward_plan(&f.owner, f.id)
        .await?
        .context("no plan")?;
    let row = frozen
        .plan
        .rows
        .iter()
        .find(|r| r.pubkey == member)
        .context("no participant")?;
    ensure!(
        row.skip == Some(Skip::NoAddress)
            && row.ecash.is_none()
            && row.recipient.is_none()
            && row.gross_sats == 0
            && row.net_sats == 0
            && row.fee_limit_sats == 0
    );
    let head = row.profile_event_id.as_deref().context("no signed head")?;
    let mut tx = pool.begin_with("BEGIN IMMEDIATE").await?;
    // A normalized invalid address also looks like NoAddress. Only a signed
    // explicit absence qualifies for this experiment.
    let raw: String =
        sqlx::query_scalar("SELECT event_json FROM observed_events WHERE owner=? AND event_id=?")
            .bind(&f.owner)
            .bind(head)
            .fetch_one(&mut *tx)
            .await?;
    let signed = VerifiedEvent::from_json(&raw)?;
    let event = signed.event();
    ensure!(event.kind == 0 && event.pubkey == member && event.id == head);
    let metadata: serde_json::Map<String, serde_json::Value> =
        serde_json::from_str(&event.content)?;
    ensure!(metadata.get("lud16").is_none_or(serde_json::Value::is_null));
    let source: String =
        sqlx::query_scalar("SELECT source FROM fixture_funding WHERE plan_hash=? AND member=?")
            .bind(&frozen.hash)
            .bind(member)
            .fetch_one(&mut *tx)
            .await?;
    // A duplicate event reuses the one private challenge. This table is
    // never a public outbox. Expiry closes the challenge, not the liability.
    sqlx::query(
        "INSERT INTO fixture_hold(operation,source,owner,feed,member,head,challenge,deadline,state)
         VALUES(?,?,?,?,?,?,?,?,'held') ON CONFLICT(owner,feed,member) DO NOTHING",
    )
    .bind(Uuid::new_v4().to_string())
    .bind(&source)
    .bind(&f.owner)
    .bind(f.id.to_string())
    .bind(member)
    .bind(head)
    .bind(Uuid::new_v4().to_string())
    .bind(f.now + 300)
    .execute(&mut *tx)
    .await?;
    let saved = sqlx::query(
        "SELECT operation,challenge,deadline FROM fixture_hold WHERE source=? AND head=?",
    )
    .bind(source)
    .bind(head)
    .fetch_one(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(Hold {
        member: member.to_owned(),
        operation: saved.get(0),
        challenge: saved.get(1),
        deadline: saved.get(2),
    })
}

fn authorization(actor: u8, endpoint: &str, payload: &[u8], now: i64) -> String {
    let event = test_event(
        actor,
        27235,
        now as u64,
        "",
        vec![
            vec!["u".into(), format!("https://example.com{endpoint}")],
            vec!["method".into(), "POST".into()],
            vec!["payload".into(), hex::encode(Sha256::digest(payload))],
            vec!["nonce".into(), Uuid::new_v4().to_string()],
        ],
    );
    format!(
        "Nostr {}",
        STANDARD.encode(serde_json::to_vec(&event).unwrap())
    )
}

fn verifier() -> http_auth::Config {
    http_auth::Config {
        public_origin: "https://example.com".into(),
        operators: vec![],
    }
}

fn target() -> String {
    let relay = "wss://relay.example.com";
    let mut bytes = vec![0, 32];
    bytes.extend(hex::decode(key(8)).unwrap());
    bytes.extend([1, relay.len() as u8]);
    bytes.extend(relay.bytes());
    let transport =
        bitcoin::bech32::encode::<Bech32>(Hrp::parse("nprofile").unwrap(), &bytes).unwrap();
    let request: PaymentRequest = serde_json::from_value(json!({
        "u":"sat","m":[PROJECT_MINT_ORIGIN],"i":"reward",
        "nut10":{"k":"P2PK","d":format!("02{}",key(7))},
        "t":[{"t":"nostr","a":transport,"g":[["n","17"]]}],
    }))
    .unwrap();
    request.to_string()
}

async fn enroll(f: &Fixture, request: Option<&str>, revision: i64) -> Result<()> {
    let method = if request.is_some() {
        "private_ecash"
    } else {
        "lightning"
    };
    if let Some(text) = request {
        PrivateDestination::from_request(text, PROJECT_MINT_ORIGIN)?;
    }
    let body = serde_json::to_vec(&json!({"expected_revision":revision, "method":method,
        "publish_recipient_and_amount":false, "payment_request":request}))?;
    let header = authorization(2, SELECT, &body, f.now);
    let auth = verifier().verify(&header, "POST", SELECT, &body, f.now)?;
    ensure!(
        f.store
            .set_reward_preference(&f.owner, &auth, f.now, revision, method, request)
            .await?
            == Some(revision + 1)
    );
    Ok(())
}

struct Review {
    member_header: String,
    enrollment_header: String,
    revision: i64,
    digest: String,
}

impl Hold {
    fn body(&self, owner: &str, revision: i64, digest: &str) -> Result<Vec<u8>> {
        Ok(serde_json::to_vec(
            &json!({"owner":owner,"member":self.member,"operation":self.operation,
            "challenge": self.challenge, "deadline": self.deadline, "amount_sat":1,
            "method":"private_ecash", "revision":revision,"request_digest":digest}),
        )?)
    }

    fn review(&self, f: &Fixture, request: &str, revision: i64) -> Result<Review> {
        let digest = PrivateDestination::from_request(request, PROJECT_MINT_ORIGIN)?.request_digest;
        let body = self.body(&f.owner, revision, &digest)?;
        // Actor 9 only simulates an independent enrollment witness. The
        // recipient, wallet lock and transport all have different test keys.
        Ok(Review {
            member_header: authorization(2, CLAIM, &body, f.now),
            enrollment_header: authorization(9, CLAIM, &body, f.now),
            revision,
            digest,
        })
    }

    // True is the one permission to issue the fixture dispatch. A process
    // crash after commit, even before submit, forces status reconciliation.
    async fn fence(
        &self,
        pool: &SqlitePool,
        owner: &str,
        review: &Review,
        now: i64,
    ) -> Result<bool> {
        ensure!(now < self.deadline);
        let body = self.body(owner, review.revision, &review.digest)?;
        let actor = verifier()
            .verify(&review.member_header, "POST", CLAIM, &body, now)?
            .actor;
        ensure!(actor == self.member);
        ensure!(
            verifier()
                .verify(&review.enrollment_header, "POST", CLAIM, &body, now)?
                .actor
                == key(9)
        );
        let mut tx = pool.begin_with("BEGIN IMMEDIATE").await?;
        let row = sqlx::query(
            "SELECT p.payment_request,o.roster_json FROM fixture_hold h
             JOIN owners o ON o.owner=h.owner
             JOIN member_reward_preferences p ON p.owner=h.owner AND p.member=h.member
             JOIN profile_heads a ON a.owner=h.owner AND a.pubkey=h.member AND a.event_id=h.head
             JOIN reward_profile_reads r ON r.owner=h.owner AND r.pubkey=h.member AND r.head_id=h.head
             WHERE h.operation=? AND h.challenge=? AND h.deadline=? AND h.owner=? AND h.member=?
               AND p.method='private_ecash' AND p.revision=? AND r.available=1
               AND r.observed_at BETWEEN ? AND ?")
            .bind(&self.operation).bind(&self.challenge).bind(self.deadline).bind(owner).bind(&actor)
            .bind(review.revision).bind(now.saturating_sub(300)).bind(now).fetch_one(&mut *tx).await?;
        let roster: Roster = serde_json::from_str(row.get("roster_json"))?;
        ensure!(roster.members.contains_key(&actor) && !roster.banned.contains(&actor));
        let target =
            PrivateDestination::from_request(row.get("payment_request"), PROJECT_MINT_ORIGIN)?;
        ensure!(target.request_digest == review.digest);
        let issued = sqlx::query(
            "UPDATE fixture_hold SET state='uncertain',route=?
            WHERE operation=? AND state='held'",
        )
        .bind(&review.digest)
        .bind(&self.operation)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        tx.commit().await?;
        Ok(issued == 1)
    }

    // Synthetic final evidence only. Never supplied by the claiming member.
    async fn confirm(&self, pool: &SqlitePool, route: &str, receipt: &str) -> Result<bool> {
        ensure!(!receipt.is_empty());
        let mut tx = pool.begin_with("BEGIN IMMEDIATE").await?;
        let changed = sqlx::query(
            "UPDATE fixture_hold SET state='settled',receipt=?
            WHERE operation=? AND route=? AND state='uncertain'",
        )
        .bind(receipt)
        .bind(&self.operation)
        .bind(route)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        ensure!(
            sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT 1 FROM fixture_hold WHERE operation=?
            AND route=? AND state='settled' AND receipt=?)"
            )
            .bind(&self.operation)
            .bind(route)
            .bind(receipt)
            .fetch_one(&mut *tx)
            .await?
        );
        tx.commit().await?;
        Ok(changed == 1)
    }
}

async fn setup() -> Result<(Fixture, SqlitePool, StoredPlan, Hold)> {
    let f = Fixture::new(0).await;
    let frozen = plan(&f, None).await?;
    let pool = open(&f).await?;
    sqlx::raw_sql(TABLES).execute(&pool).await?;
    ensure!(record(&f, &pool, &key(2)).await.is_err());
    for n in [2, 3, 4] {
        // Put independent test funding against all three to check that
        // neither the outage nor the working recipient can use this path.
        sqlx::query("INSERT INTO fixture_funding VALUES(?,?,?,1)")
            .bind(Uuid::new_v4().to_string())
            .bind(&frozen.hash)
            .bind(key(n))
            .execute(&pool)
            .await?;
    }
    ensure!(record(&f, &pool, &key(3)).await.is_err());
    ensure!(record(&f, &pool, &key(4)).await.is_err());
    let hold = record(&f, &pool, &key(2)).await?;
    Ok((f, pool, frozen, hold))
}

#[tokio::test]
async fn first_reward_normalized_invalid_address_is_not_signed_absence() -> Result<()> {
    let f = Fixture::new(0).await;
    let frozen = plan(&f, Some("member@pay.test")).await?;
    let pool = open(&f).await?;
    sqlx::raw_sql(TABLES).execute(&pool).await?;
    sqlx::query("INSERT INTO fixture_funding VALUES(?,?,?,1)")
        .bind(Uuid::new_v4().to_string())
        .bind(&frozen.hash)
        .bind(key(2))
        .execute(&pool)
        .await?;
    assert!(record(&f, &pool, &key(2)).await.is_err());
    assert_eq!(
        sqlx::query_scalar::<_, i64>("SELECT count(*) FROM fixture_hold")
            .fetch_one(&pool)
            .await?,
        0
    );
    Ok(())
}

#[tokio::test]
async fn first_reward_one_hold_one_fence_and_original_receipt_after_ack_loss() -> Result<()> {
    let (f, pool, frozen, hold) = setup().await?;
    let request = target();
    let mut review = hold.review(&f, &request, 1)?;
    assert!(hold.fence(&pool, &f.owner, &review, f.now).await.is_err());
    enroll(&f, Some(&request), 0).await?;
    let body = hold.body(&f.owner, 1, &review.digest)?;
    review.member_header = authorization(3, CLAIM, &body, f.now);
    assert!(hold.fence(&pool, &f.owner, &review, f.now).await.is_err());
    review.member_header = authorization(2, CLAIM, &body, f.now);
    review.enrollment_header = review.member_header.clone();
    assert!(hold.fence(&pool, &f.owner, &review, f.now).await.is_err());
    let review = hold.review(&f, &request, 1)?;
    assert!(
        hold.fence(&pool, &f.owner, &review, f.now + 61)
            .await
            .is_err()
    );
    assert!(
        hold.fence(&pool, &f.owner, &review, hold.deadline)
            .await
            .is_err()
    );
    let retry = record(&f, &pool, &key(2)).await?;
    assert_eq!(hold.operation, retry.operation);
    assert_eq!(hold.challenge, retry.challenge);
    let second = retry.review(&f, &request, 1)?;
    let (a, b) = tokio::join!(
        hold.fence(&pool, &f.owner, &review, f.now),
        retry.fence(&pool, &f.owner, &second, f.now)
    );
    assert_ne!(a?, b?);
    pool.close().await;
    let pool = open(&f).await?;
    assert!(!hold.fence(&pool, &f.owner, &review, f.now).await?);
    assert_eq!(
        sqlx::query_scalar::<_, i64>("SELECT count(*) FROM fixture_hold WHERE state='uncertain'")
            .fetch_one(&pool)
            .await?,
        1
    );
    // A returning external wallet cannot redirect the ambiguous release.
    enroll(&f, None, 1).await?;
    assert!(hold.fence(&pool, &f.owner, &second, f.now).await.is_err());
    assert!(
        hold.confirm(&pool, "another route", "fixture-result")
            .await
            .is_err()
    );
    assert!(
        hold.confirm(&pool, &review.digest, "fixture-result")
            .await?
    );
    pool.close().await;
    let pool = open(&f).await?;
    assert!(
        !hold
            .confirm(&pool, &review.digest, "fixture-result")
            .await?
    );
    assert!(
        hold.confirm(&pool, &review.digest, "different")
            .await
            .is_err()
    );
    assert_eq!(
        sqlx::query_scalar::<_, i64>("SELECT count(*) FROM fixture_hold")
            .fetch_one(&pool)
            .await?,
        1
    );
    assert_eq!(f.store.reward_plan(&f.owner, f.id).await?, Some(frozen));
    Ok(())
}

#[tokio::test]
async fn first_reward_discovery_loss_preference_changes_and_returning_address_hold_release()
-> Result<()> {
    let (f, pool, frozen, hold) = setup().await?;
    let request = target();
    let review = hold.review(&f, &request, 1)?;
    enroll(&f, Some(&request), 0).await?;
    f.store
        .record_reward_profile_read(&f.owner, &key(2), false, f.now)
        .await?;
    assert!(hold.fence(&pool, &f.owner, &review, f.now).await.is_err());
    f.store
        .record_reward_profile_read(&f.owner, &key(2), true, f.now)
        .await?;
    enroll(&f, None, 1).await?;
    enroll(&f, Some(&request), 2).await?;
    assert!(hold.fence(&pool, &f.owner, &review, f.now).await.is_err());
    let current = hold.review(&f, &request, 3)?;
    f.store
        .remember_profile(
            &f.owner,
            &profile(2, f.now + 1, Some("member2@example.com")),
        )
        .await?;
    f.store
        .record_reward_profile_read(&f.owner, &key(2), true, f.now + 1)
        .await?;
    assert!(
        hold.fence(&pool, &f.owner, &current, f.now + 1)
            .await
            .is_err()
    );
    assert_eq!(
        sqlx::query_scalar::<_, String>("SELECT state FROM fixture_hold")
            .fetch_one(&pool)
            .await?,
        "held"
    );
    assert_eq!(f.store.reward_plan(&f.owner, f.id).await?, Some(frozen));
    Ok(())
}
