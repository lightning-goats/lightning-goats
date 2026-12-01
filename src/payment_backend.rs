//! The project's invoice and settlement boundary. Application handlers own the
//! immutable intent and validate the returned invoice and claim before crediting.
use anyhow::Result;
use futures_util::future::BoxFuture;
use serde::{Deserialize, Serialize};
use serde_json::json;
use uuid::Uuid;

use crate::config::ProjectCollectorConfig;

#[derive(Debug, Clone, Serialize)]
pub struct ContributionInvoice<'a> {
    pub request_id: Uuid,
    pub amount_sat: u64,
    pub user: &'a str,
    pub credit_pool: &'a str,
    pub description: &'a str,
    pub zap: bool,
}

#[derive(Debug, Clone, Serialize)]
#[serde(untagged)]
pub enum InvoiceRequest<'a> {
    Contribution(ContributionInvoice<'a>),
    Contact {
        contact_id: Uuid,
        description_hash: &'a str,
    },
    Treasury {
        treasury_id: Uuid,
        amount_sat: u64,
        description_hash: &'a str,
    },
}

#[derive(Debug, Clone, Copy)]
pub enum ClaimPurpose {
    Contribution,
    Contact,
    Treasury,
}

#[derive(Debug, Deserialize)]
pub struct OriginalInvoice {
    pub request_id: String,
    pub invoice: String,
    pub payment_hash: String,
}

#[derive(Debug, Deserialize)]
pub struct ClaimStatus {
    pub request_id: String,
    pub payment_hash: String,
    pub amount_sat: u64,
    pub proof_digest: Option<String>,
}

pub trait InvoiceBackend: Send + Sync {
    fn issue<'a>(&'a self, request: InvoiceRequest<'a>) -> BoxFuture<'a, Result<String>>;
    fn original_invoice<'a>(
        &'a self,
        request_id: &'a str,
    ) -> BoxFuture<'a, Result<Option<OriginalInvoice>>>;
    fn claim_status<'a>(
        &'a self,
        request_id: &'a str,
        purpose: ClaimPurpose,
    ) -> BoxFuture<'a, Result<ClaimStatus>>;
}

impl InvoiceBackend for ProjectCollectorConfig {
    fn issue<'a>(&'a self, request: InvoiceRequest<'a>) -> BoxFuture<'a, Result<String>> {
        #[derive(Deserialize)]
        struct Reply {
            invoice: String,
        }

        Box::pin(async move {
            self.validate()?;
            let reply: Reply =
                crate::private_ipc::request(&self.socket, self.peer_uid, &request, 65536, 20)
                    .await?;
            Ok(reply.invoice)
        })
    }

    fn original_invoice<'a>(
        &'a self,
        request_id: &'a str,
    ) -> BoxFuture<'a, Result<Option<OriginalInvoice>>> {
        Box::pin(async move {
            self.validate()?;
            crate::private_ipc::request(
                &self.socket,
                self.peer_uid,
                &json!({"feeder_invoice_lookup": request_id}),
                65536,
                20,
            )
            .await
        })
    }

    fn claim_status<'a>(
        &'a self,
        request_id: &'a str,
        purpose: ClaimPurpose,
    ) -> BoxFuture<'a, Result<ClaimStatus>> {
        let request = match purpose {
            ClaimPurpose::Contribution => json!({"claim_status": request_id}),
            ClaimPurpose::Contact => json!({"contact_claim_status": request_id}),
            ClaimPurpose::Treasury => json!({"treasury_claim_status": request_id}),
        };
        Box::pin(async move {
            self.validate()?;
            crate::private_ipc::request(&self.socket, self.peer_uid, &request, 65536, 20).await
        })
    }
}
