"""Check the reviewed source surface. This test never contacts a provider.

Give the unmodified SDK source directory at the revision below. The local
reserve bridge and patches are read separately. A mismatch calls for review,
never a change to the internal invoice gate.
"""
import hashlib
import re
import sys
from pathlib import Path

REVISION = "5bb1ca5229cd4d6d4e8cf66dfe9d01224db6cd2d"
SDK_BLOBS = {
    "crates/spark-service-provider/sspd/src/lightning/receive.rs": "fc96dcd354efc87b1fe51ef7a99d833f387642f2",
    "crates/spark-service-provider/sspd/src/lightning/ldk.rs": "9b1d50d7ea93ad0bfcb0cc67fe71ad390255bc4f",
    "crates/spark-service-provider/sspd/src/lightning/node.rs": "3c7520963fea30dd4b30e4df4e7aa2c7ee64b5aa",
    "crates/spark/schema/spark.graphql": "3ef20117c0a67c36db9409a23b16fed57977cfeb",
    "crates/spark/schema/queries.graphql": "c9fd503c215d7c32e5821879713b126a1fded36f",
    "crates/spark/protos/spark/spark.proto": "5fa0642e9721ea7ea2b4d011a04378ca95280002",
    "crates/spark/src/services/lightning.rs": "9b6b9adb70d07004d549b614d1910379579173b3",
    "crates/breez-sdk/core/src/sdk/payments/receive.rs": "e4c153dcb163ec966e959232c5fe93a63693282c",
    "crates/breez-sdk/core/src/sdk/payments/polling.rs": "440183137fffac73883e392a09d4b1e32e9a886b",
}
BRIDGE_SHA256 = {
    "wallet/prepare-spark.sh": "26f6446a47fad3fec9cf901371f5f6ae36bc35c7ad276667d81079ad44fd9921",
    "wallet/src/provider.rs": "02ddaedee55ad1a478547e4a3004e857c41ce77558b6ffa21daf112d82aa31bf",
    "wallet/spark.patch": "f67c4c1dfbe036e1809cd6fbe4f1be0f301f6db6e6e7f8ebfcd0b76c67839f9c",
    "wallet/lock.patch": "401083ce850cbebc8b5af5634c796da2f9bbcf144889351cd922c4ab762aa71a",
    "mint/adapter.py": "372d92dfefd477a445d28a4dc97f4c364eaaf86eb0a25587315a0d9ade095f36",
    "mint/nutshell.patch": "4af905b9877090293c7cd77885a460ee150d0ff47cdc438ea0a9f89afb292cf1",
}


def load(root, expected, *, git=False):
    files = {}
    for name, pin in expected.items():
        data = (root / name).read_bytes()
        if git:
            # Compare public Git object identifiers only.
            value = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False)
        else:
            value = hashlib.sha256(data)
        if value.hexdigest() != pin:
            raise SystemExit(f"Review source drift in {name}")
        files[name] = data.decode()
    return files


def check(sdk):
    if not __debug__:
        raise SystemExit("Assertions required")
    source = load(sdk, SDK_BLOBS, git=True)
    bridge = load(Path(__file__).resolve().parents[1], BRIDGE_SHA256)
    assert "spark_rev=" + REVISION in bridge["wallet/prepare-spark.sh"]
    patch = bridge["wallet/spark.patch"]
    for token in ("InvoiceDescription::DescriptionHash", "InvoicePreimage::FromSigner",
                  "poll_then_process_lightning_receive(self, ssp_id)"):
        assert token in patch
    for token in ("prefer_spark_over_lightning = false", "prefer_spark: false",
                  "PaymentStatus::Completed", "PaymentType::Receive",
                  "goats_receive_transfer(&invoice.lookup_reference)",
                  "hex::encode(Sha256::digest(decoded)) == hash"):
        assert token in bridge["wallet/src/provider.rs"]

    wallet = source["crates/spark/src/services/lightning.rs"]
    for token in ("InvoicePreimage::FromSigner", "InvoicePreimage::FromCaller(preimage)",
                  "InvoicePreimage::Hodl(payment_hash) => (payment_hash, None)",
                  "store_encrypted_preimage_shares(", "validate_received_invoice("):
        assert token in wallet
    core = "crates/breez-sdk/core/src/sdk/payments/"
    assert "(InvoicePreimage::FromCaller(preimage), false)" in source[core + "receive.rs"]
    assert "fetch_and_process_payment(" in source[core + "polling.rs"]
    schema = source["crates/spark/schema/spark.graphql"]
    mutations = schema.split("type Mutation {", 1)[1].split("\n}", 1)[0]
    fields = re.findall(r"^  ([a-z_]+)\(", mutations, re.M)
    assert sorted(f for f in fields if "lightning" in f) == [
        "request_lightning_receive", "request_lightning_send"
    ]
    assert not any(re.search("cancel|retire|exclude|abort", f) for f in fields)
    queries = source["crates/spark/schema/queries.graphql"]
    assert "mutation RequestLightningReceive(" in queries
    assert "TRANSFER_CANCELED" in schema
    proto = source["crates/spark/protos/spark/spark.proto"]
    assert "string transfer_id" in proto.split("message ProvidePreimageRequest {")[1].split("}")[0]
    provider = "crates/spark-service-provider/sspd/src/lightning/"
    assert "async fn cancel_hold_invoice(" in source[provider + "node.rs"]
    assert "deps.node.cancel_hold_invoice(&payment_hash).await?" in source[provider + "receive.rs"]
    assert '"Bolt11FailForHash"' in source[provider + "ldk.rs"]
    print(f"PASS {len(source)} SDK blobs and {len(bridge)} bridge inputs match")
    print("BLOCKED no demonstrated wallet operation for final inbound exclusion")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python provider_surface.py UNMODIFIED_SDK_SOURCE")
    check(Path(sys.argv[1]))
