# Offline recovery of EVM records

Run `scripts/backup_contracts.py` from the MCP checkout on a POSIX host using Python 3.10 or later. It has no network operations or wallet dependencies. All paths and the exact `DCN_EVM_PROJECT` must be explicit. Use `local` for the default layout. Give each restored project a separate artifact root.

## Scope and trust

The snapshot includes one project's in-flight recovery keys, requests, proposals, submitted transaction guards, compiled artifacts, retained compiler inputs, saved results and approval evidence. Approval signatures remain in the offline snapshot. Restore never installs grants. Treat snapshots as highly sensitive, including source code and signatures that could still authorize a pending operation. Use encrypted, owner-only storage and an independent protected register for the latest snapshot fingerprint and time. The tool writes plaintext files with owner-only permissions. SHA-256 integrity checking relies on the operator supplying a trusted fingerprint.

Account directories, signing keys, host configuration, PT publication records, other projects and the API database are outside the allowlist. Back up these systems separately under their own recovery policies. Keep secrets out of submitted source and arguments. Any secret embedded in an artifact will also be present in its copy.

## Snapshot

1. Stop all MCP processes for this root and all approval imports, revocations and wallet operations. Coordinate with the API owner to preserve its proposal and transaction journal at the same cut. The offline flag records an operator assertion. The helper checks for changes across scans but cannot stop another writer.
2. Use absolute physical paths with existing trusted parents. The snapshot directory must be new and outside the artifact root. Symlinks and hard-linked records are rejected. Each record must fit within 128 MiB.
3. Use the same private, pre-created, durable registry outside the snapshot and artifact directories for every offline backup and restore. The CLI atomically advances a per-project checkpoint after a verified capture. Restore requires that latest digest even if an older snapshot passes standalone verification. The register cannot detect simultaneous rollback of all copies or changes never captured. Preserve the independent API journal and reconcile the wallet before resuming.
4. Save the printed fingerprint independently, then verify the copy on the recovery medium.

```sh
python3 scripts/backup_contracts.py backup --offline --registry /srv/checkpoints --project example \
  --root /srv/dcn/artifacts --snapshot /vault/example-001
python3 scripts/backup_contracts.py verify --project example \
  --snapshot /vault/example-001 --sha256 "$TRUSTED_SHA256"
```

Record snapshots alongside releases and after submissions. Keep prior versions until restore drills and reconciliation cover all pending, replaced and uncertain submissions. Retain approval evidence under the operator's access and retention policy.

## Recovery drill

Keep signing disabled. Use a new directory even for retries. Restore refuses an existing root, including an empty one, so a newer submission ledger cannot be overwritten.

```sh
python3 scripts/backup_contracts.py restore --offline --registry /srv/checkpoints --project example \
  --snapshot /vault/example-001 --sha256 "$TRUSTED_SHA256" \
  --root /srv/dcn/recovery-001
```

The helper verifies the manifest, project, content hashes, submission references and copied files. It stages the recovered tree privately and publishes the complete `contracts` directory in one rename. After a disk or interruption error, leave the failed directory isolated and start again in another new directory.

Before activation, check every local proposal and request against the latest server status, wallet nonces, receipts and replacement history. Confirm transaction hashes, including broadcasts after the snapshot. An older valid fingerprint cannot establish freshness. If an outcome remains uncertain, leave that wallet disabled and reconcile with the API operator. Never replay a send to determine its outcome. Require fresh independent approval before any new transaction. After reconciliation, configure the new artifact root and matching project on exactly one writer. Keep the older deployment offline.

Exercise `python3 -m unittest discover -s tests -p test_backup_contracts.py` from the checkout. The drill uses synthetic temporary data, including a simulated full disk, changed records, a missing submission and an attempted rollback.
