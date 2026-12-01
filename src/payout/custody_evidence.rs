//! The receive core uses this custody interface to verify retained evidence
//! and fence replacements. Submission belongs to the separate payout worker.
use anyhow::Result;
use futures_util::future::BoxFuture;
use serde::Deserialize;
use serde_json::json;
use uuid::Uuid;

use crate::config::ProjectCollectorConfig;

use super::cashu::{self, ExecutionRequest, ReplacementFence};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct MemberReceipt {
    pub amount_sat: u64,
    pub fee_sat: u64,
}

pub(crate) trait CustodyEvidence: Send + Sync {
    fn settled_fee<'a>(&'a self, claim: &'a ExecutionRequest)
    -> BoxFuture<'a, Result<Option<u64>>>;
    fn member_receipt<'a>(
        &'a self,
        feed: Uuid,
        member: &'a str,
        terms_hash: &'a str,
    ) -> BoxFuture<'a, Result<Option<MemberReceipt>>>;
    fn reclaim_receipt<'a>(
        &'a self,
        feed: Uuid,
        plan: &'a str,
        member: &'a str,
    ) -> BoxFuture<'a, Result<Option<u64>>>;
    fn replacement_fence<'a>(
        &'a self,
        original: &'a ExecutionRequest,
    ) -> BoxFuture<'a, Result<Option<ReplacementFence>>>;
    fn bind_replacement<'a>(
        &'a self,
        original: &'a ExecutionRequest,
        replacement: &'a ExecutionRequest,
        digest: &'a str,
    ) -> BoxFuture<'a, Result<()>>;
    fn retire_replacement<'a>(
        &'a self,
        original: Uuid,
        candidate: &'a ExecutionRequest,
    ) -> BoxFuture<'a, Result<bool>>;
}

impl CustodyEvidence for ProjectCollectorConfig {
    fn settled_fee<'a>(
        &'a self,
        claim: &'a ExecutionRequest,
    ) -> BoxFuture<'a, Result<Option<u64>>> {
        Box::pin(cashu::settled_fee(self, claim))
    }

    fn member_receipt<'a>(
        &'a self,
        feed: Uuid,
        member: &'a str,
        terms_hash: &'a str,
    ) -> BoxFuture<'a, Result<Option<MemberReceipt>>> {
        Box::pin(async move {
            let request =
                json!({"member_ecash_receipt":feed,"member":member,"terms_hash":terms_hash});
            crate::private_ipc::request(&self.socket, self.peer_uid, &request, 65536, 20).await
        })
    }

    fn reclaim_receipt<'a>(
        &'a self,
        feed: Uuid,
        plan: &'a str,
        member: &'a str,
    ) -> BoxFuture<'a, Result<Option<u64>>> {
        Box::pin(async move {
            let request = json!({"reclaim_receipt":feed,"plan":plan,"member":member});
            crate::private_ipc::request(&self.socket, self.peer_uid, &request, 65536, 20).await
        })
    }

    fn replacement_fence<'a>(
        &'a self,
        original: &'a ExecutionRequest,
    ) -> BoxFuture<'a, Result<Option<ReplacementFence>>> {
        Box::pin(cashu::replacement_fence(self, original))
    }

    fn bind_replacement<'a>(
        &'a self,
        original: &'a ExecutionRequest,
        replacement: &'a ExecutionRequest,
        digest: &'a str,
    ) -> BoxFuture<'a, Result<()>> {
        Box::pin(cashu::bind_replacement(self, original, replacement, digest))
    }

    fn retire_replacement<'a>(
        &'a self,
        original: Uuid,
        candidate: &'a ExecutionRequest,
    ) -> BoxFuture<'a, Result<bool>> {
        Box::pin(cashu::retire_replacement_at_collector(
            self, original, candidate,
        ))
    }
}
