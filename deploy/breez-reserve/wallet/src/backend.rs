use std::{future::Future, pin::Pin};

use anyhow::Result;
use serde_json::Value;

use crate::{Create, Invoice, Pay};

pub(crate) type BackendFuture<'a, T> = Pin<Box<dyn Future<Output = Result<T>> + Send + 'a>>;

pub(crate) struct WalletInfo {
    pub identity: String,
    pub balance_sats: u64,
    pub last_synced_at: Option<u64>,
    pub sync_failed: bool,
}

pub(crate) trait PreparedPayment: Send {
    fn fee_sats(&self) -> u64;

    // An ambiguous submission is a distinct outcome. The caller reconciles
    // by the original operation ID and never prepares another payment.
    fn submit<'a>(
        self: Box<Self>,
        request: &'a Pay,
        hash: &'a str,
        amount: u64,
    ) -> BackendFuture<'a, Option<Value>>
    where
        Self: 'a;
}

pub(crate) trait LightningBackend: Send + Sync {
    fn info(&self) -> BackendFuture<'_, WalletInfo>;
    fn create<'a>(&'a self, request: &'a Create) -> BackendFuture<'a, (String, String)>;
    fn receive_status<'a>(&'a self, invoice: &'a Invoice) -> BackendFuture<'a, Option<Value>>;
    fn prepare<'a>(
        &'a self,
        invoice: &'a str,
        amount: u64,
    ) -> BackendFuture<'a, Box<dyn PreparedPayment + 'a>>;
    fn outgoing<'a>(
        &'a self,
        request: &'a Pay,
        hash: &'a str,
        amount: u64,
    ) -> BackendFuture<'a, Option<Value>>;
    fn disconnect(&self) -> BackendFuture<'_, ()>;
}
