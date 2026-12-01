//! Wallet operations for outgoing payments. Core claims and the payout journal
//! remain responsible for deciding when a payment can be submitted.
use anyhow::Result;
use futures_util::future::BoxFuture;
use serde_json::{Value, json};
use std::path::PathBuf;
use uuid::Uuid;

use super::{
    cashu::{self, CollectorResult, ExecutionRequest, MemberExecution, ReplacementFence},
    funding::RetainedAllocation,
    invoice::ValidatedInvoice,
    operator::{DirectExecution, DirectStatus, Execution},
};
use crate::core_bridge::AuthenticatedCashuLease;

pub(crate) trait PayoutBackend: Send + Sync {
    fn lookup<'a>(
        &'a self,
        invoice: &'a ValidatedInvoice,
        limit: u64,
    ) -> BoxFuture<'a, Result<CollectorResult>>;
    fn fee<'a>(
        &'a self,
        invoice: &'a ValidatedInvoice,
        feed: Uuid,
        gross: u64,
        lots: &'a [RetainedAllocation],
    ) -> BoxFuture<'a, Result<u64>>;
    fn replacement_fee<'a>(
        &'a self,
        invoice: &'a ValidatedInvoice,
        original: Uuid,
        fence: &'a str,
    ) -> BoxFuture<'a, Result<u64>>;
    fn fence<'a>(
        &'a self,
        original: &'a ExecutionRequest,
    ) -> BoxFuture<'a, Result<ReplacementFence>>;
    fn submit<'a>(
        &'a self,
        lease: &'a AuthenticatedCashuLease,
        payload: &'a Value,
    ) -> BoxFuture<'a, Result<CollectorResult>>;
    fn member_ecash<'a>(
        &'a self,
        terms: &'a MemberExecution,
    ) -> BoxFuture<'a, Result<DirectStatus>>;
    fn operator_lightning<'a>(
        &'a self,
        terms: &'a Execution,
    ) -> BoxFuture<'a, Result<CollectorResult>>;
    fn operator_ecash<'a>(
        &'a self,
        terms: &'a DirectExecution,
    ) -> BoxFuture<'a, Result<DirectStatus>>;
    fn operator_status<'a>(
        &'a self,
        feed: &'a str,
        invoice: &'a str,
    ) -> BoxFuture<'a, Result<CollectorResult>>;
    fn reclaim_receipt<'a>(
        &'a self,
        request_id: &'a str,
        plan: &'a str,
        member: &'a str,
    ) -> BoxFuture<'a, Result<Option<i64>>>;
}

pub(crate) struct ProjectCustody {
    socket: PathBuf,
    uid: u32,
}

impl ProjectCustody {
    pub(crate) fn new(socket: PathBuf, uid: u32) -> Self {
        Self { socket, uid }
    }
}

impl PayoutBackend for ProjectCustody {
    fn lookup<'a>(
        &'a self,
        invoice: &'a ValidatedInvoice,
        limit: u64,
    ) -> BoxFuture<'a, Result<CollectorResult>> {
        Box::pin(cashu::lookup(&self.socket, self.uid, invoice, limit))
    }

    fn fee<'a>(
        &'a self,
        invoice: &'a ValidatedInvoice,
        feed: Uuid,
        gross: u64,
        lots: &'a [RetainedAllocation],
    ) -> BoxFuture<'a, Result<u64>> {
        Box::pin(cashu::payout_fee(
            &self.socket,
            self.uid,
            invoice,
            feed,
            gross,
            lots,
        ))
    }

    fn replacement_fee<'a>(
        &'a self,
        invoice: &'a ValidatedInvoice,
        original: Uuid,
        fence: &'a str,
    ) -> BoxFuture<'a, Result<u64>> {
        Box::pin(cashu::replacement_fee(
            &self.socket,
            self.uid,
            invoice,
            original,
            fence,
        ))
    }

    fn fence<'a>(
        &'a self,
        original: &'a ExecutionRequest,
    ) -> BoxFuture<'a, Result<ReplacementFence>> {
        Box::pin(cashu::fence_expired_payout(
            &self.socket,
            self.uid,
            original,
        ))
    }

    fn submit<'a>(
        &'a self,
        lease: &'a AuthenticatedCashuLease,
        payload: &'a Value,
    ) -> BoxFuture<'a, Result<CollectorResult>> {
        Box::pin(cashu::submit(&self.socket, self.uid, lease, payload))
    }

    fn member_ecash<'a>(
        &'a self,
        terms: &'a MemberExecution,
    ) -> BoxFuture<'a, Result<DirectStatus>> {
        Box::pin(async move {
            crate::private_ipc::request(&self.socket, self.uid, &terms.payload(), 65536, 30).await
        })
    }

    fn operator_lightning<'a>(
        &'a self,
        terms: &'a Execution,
    ) -> BoxFuture<'a, Result<CollectorResult>> {
        Box::pin(async move {
            let result: CollectorResult =
                crate::private_ipc::request(&self.socket, self.uid, &terms.payload(), 65536, 30)
                    .await?;
            result.verified_fee(&terms.payment_hash, terms.amount_sat, terms.maximum_fee_sat)?;
            Ok(result)
        })
    }

    fn operator_ecash<'a>(
        &'a self,
        terms: &'a DirectExecution,
    ) -> BoxFuture<'a, Result<DirectStatus>> {
        Box::pin(async move {
            let a = &terms.allocation;
            let payload = json!({"operator_ecash":{"feed":a.request_id,"mint":terms.wallet.mint,
                "recipient":terms.wallet.recipient,"plan_hash":a.plan_hash,"gross":a.operator_sats,
                "member":a.member_reserved_sats,"lots":terms.lots,"fee_limit":terms.fee_limit}});
            crate::private_ipc::request(&self.socket, self.uid, &payload, 65536, 30).await
        })
    }

    fn operator_status<'a>(
        &'a self,
        feed: &'a str,
        invoice: &'a str,
    ) -> BoxFuture<'a, Result<CollectorResult>> {
        Box::pin(async move {
            let payload = json!({"reconcile_operator":feed,"invoice":invoice});
            crate::private_ipc::request(&self.socket, self.uid, &payload, 65536, 30).await
        })
    }

    fn reclaim_receipt<'a>(
        &'a self,
        request_id: &'a str,
        plan: &'a str,
        member: &'a str,
    ) -> BoxFuture<'a, Result<Option<i64>>> {
        Box::pin(async move {
            let payload = json!({"reclaim_receipt":request_id,"plan":plan,"member":member});
            crate::private_ipc::request(&self.socket, self.uid, &payload, 65536, 20).await
        })
    }
}
