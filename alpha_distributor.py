#!/usr/bin/env python3
"""
Automated alpha distribution helper for newly created Bittensor subnets.

Given a CSV or JSON list of pledger wallets and their contributed TAO,
the script calculates the proportional alpha amounts after accounting
for on-chain gas fees, then transfers stake to each coldkey using the
Bittensor SDK (>=9.12).

Example:
    python alpha_distributor.py \
        --recipients-file recipients.sample.csv \
        --wallet-name treasury \
        --wallet-hotkey owner_hotkey \
        --network test \
        --netuid 42 \
        --total-raised 1000 \
        --alpha-pool 1000 \
        --transfer-fee-tao 0.002 \
        --report-path reports/latest.json
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple, Dict, Any

import bittensor as bt
import requests
from bittensor.core.chain_data.dynamic_info import DynamicInfo
from bittensor.core.chain_data.subnet_hyperparameters import SubnetHyperparameters
from bittensor.utils.balance import Balance


Number = float
RAO_PER_TAO = 10**9


def serialize_subnet_snapshot(
    subnet_info: DynamicInfo, hyperparams: SubnetHyperparameters
) -> dict[str, Any]:
    """Normalize a subnet snapshot for logging/reporting."""

    price_tao = subnet_info.price.tao if subnet_info.price else None
    return {
        "netuid": subnet_info.netuid,
        "symbol": subnet_info.symbol.strip(),
        "name": subnet_info.subnet_name.strip(),
        "owner_hotkey": subnet_info.owner_hotkey,
        "owner_coldkey": subnet_info.owner_coldkey,
        "price_tao": price_tao,
        "tao_pool": subnet_info.tao_in.tao,
        "alpha_pool": subnet_info.alpha_in.tao,
        "tempo": subnet_info.tempo,
        "blocks_since_last_step": subnet_info.blocks_since_last_step,
        "registration_allowed": hyperparams.registration_allowed,
        "transfers_enabled": hyperparams.transfers_enabled,
        "serving_rate_limit": hyperparams.serving_rate_limit,
        "max_validators": hyperparams.max_validators,
        "min_burn_tao": Balance.from_rao(hyperparams.min_burn).tao,
        "max_burn_tao": Balance.from_rao(hyperparams.max_burn).tao,
    }


@dataclass
class Recipient:
    """Represents a pledger's coldkey and their allocation."""

    address: str
    pledged_tao: Number
    share: Number = 0.0
    alpha_amount: Number = 0.0
    status: str = "pending"
    attempts: int = 0
    error: str | None = None

    def to_dict(self) -> dict:
        payload = asdict(self)
        # Rounded values read easier in JSON
        payload["pledged_tao"] = round(self.pledged_tao, 8)
        payload["share"] = round(self.share, 8)
        payload["alpha_amount"] = round(self.alpha_amount, 8)
        return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Distribute alpha proportionally with retryable stake transfers."
    )
    parser.add_argument(
        "--recipients-file",
        type=Path,
        help="CSV/JSON file with pledger coldkeys. Accepts optional pledged_tao column.",
    )
    parser.add_argument(
        "--contributors-file",
        type=Path,
        help="Alternative input file containing ONE column of wallet addresses (CSV/JSON/TXT).",
    )
    parser.add_argument(
        "--funding-address",
        help="Coldkey address that collected community TAO (used to infer pledges when amounts are missing).",
    )
    parser.add_argument(
        "--wallet-name",
        required=True,
        help="Hot/cold wallet name that owns the alpha stake.",
    )
    parser.add_argument(
        "--wallet-hotkey",
        required=True,
        help="Wallet hotkey that currently holds the alpha stake.",
    )
    parser.add_argument(
        "--network",
        default="test",
        help="Bittensor network (e.g., test, finney, local).",
    )
    parser.add_argument(
        "--netuid",
        required=True,
        type=int,
        help="Subnet netuid that minted the alpha.",
    )
    parser.add_argument(
        "--total-raised",
        required=True,
        type=float,
        help="Total TAO committed by the community (used for validation).",
    )
    parser.add_argument(
        "--alpha-pool",
        required=True,
        type=float,
        help="Alpha (TAO equivalent) amount available for distribution before gas.",
    )
    parser.add_argument(
        "--transfer-fee-tao",
        type=float,
        default=0.001,
        help="Estimated gas fee per transfer in TAO deducted from the reward pool.",
    )
    parser.add_argument(
        "--reserve-alpha",
        type=float,
        default=0.0,
        help="Optional alpha buffer to keep staked after distribution.",
    )
    parser.add_argument(
        "--min-payout",
        type=float,
        default=0.0,
        help="Skip payouts below this TAO-equivalent amount.",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=5,
        help="Maximum attempts per transfer before marking as failed.",
    )
    parser.add_argument(
        "--initial-backoff",
        type=float,
        default=5.0,
        help="Seconds to wait before the first retry (doubles each failure).",
    )
    parser.add_argument(
        "--wait-finalization",
        action="store_true",
        help="Wait for block finalization in addition to inclusion.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute allocations without submitting on-chain transactions.",
    )
    parser.add_argument(
        "--report-path",
        type=Path,
        default=Path("alpha_distribution_report.json"),
        help="Where to store the execution summary.",
    )
    parser.add_argument(
        "--log-level",
        choices=["info", "debug", "warning"],
        default="info",
        help="Verbosity for console logs.",
    )
    parser.add_argument(
        "--transfers-api-url",
        default="https://api.subquery.network/sq/TaoStats/bittensor-indexer",
        help="GraphQL endpoint used to fetch transfer history (same as btcli wallet history).",
    )
    parser.add_argument(
        "--max-transfer-records",
        type=int,
        default=1000,
        help="Maximum transfer records to request from the indexer.",
    )
    parser.add_argument(
        "--min-block",
        type=int,
        help="Ignore transfers recorded before this block number.",
    )
    parser.add_argument(
        "--max-block",
        type=int,
        help="Ignore transfers recorded after this block number.",
    )
    return parser.parse_args()


def load_recipients(path: Path) -> Tuple[List[Recipient], bool]:
    """Return recipients and whether pledged amounts need to be inferred."""

    if not path.exists():
        raise FileNotFoundError(f"Recipients file not found: {path}")

    def _build(rec_dict: dict, pledged_present: bool) -> Recipient:
        pledged = float(rec_dict["pledged_tao"]) if pledged_present else 0.0
        return Recipient(address=rec_dict["address"], pledged_tao=pledged)

    if path.suffix.lower() == ".json":
        payload = json.loads(path.read_text())
        records = payload if isinstance(payload, list) else payload.get("recipients", [])
        if not records:
            raise ValueError("Recipients JSON is empty.")
        pledged_present = "pledged_tao" in records[0]
        recipients = [_build(record, pledged_present) for record in records]
        return recipients, not pledged_present

    if path.suffix.lower() == ".csv":
        recipients: List[Recipient] = []
        with path.open() as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames or "address" not in reader.fieldnames:
                raise ValueError(
                    f"Recipients CSV requires at least an 'address' column. Fields: {reader.fieldnames}"
                )
            pledged_present = "pledged_tao" in reader.fieldnames
            for row in reader:
                address = row["address"].strip()
                if not address:
                    continue
                record = {"address": address}
                if pledged_present:
                    record["pledged_tao"] = row["pledged_tao"]
                recipients.append(_build(record, pledged_present))
        if not recipients:
            raise ValueError("Recipients CSV is empty.")
        return recipients, not pledged_present

    # Treat as plain text list (one address per line)
    recipients = [
        Recipient(address=line.strip(), pledged_tao=0.0)
        for line in path.read_text().splitlines()
        if line.strip()
    ]
    if not recipients:
        raise ValueError("Recipients file is empty.")
    return recipients, True


def load_contributors(path: Path) -> List[Recipient]:
    if not path.exists():
        raise FileNotFoundError(f"Contributors file not found: {path}")
    if path.suffix.lower() in {".json", ".csv"}:
        recs, _ = load_recipients(path)
        return recs
    recipients = [
        Recipient(address=line.strip(), pledged_tao=0.0)
        for line in path.read_text().splitlines()
        if line.strip()
    ]
    if not recipients:
        raise ValueError("Contributors file is empty.")
    return recipients


def fetch_transfers_for_wallet(
    api_url: str,
    wallet_address: str,
    max_records: int,
) -> list[dict]:
    """Uses the same SubQuery endpoint as `btcli wallet history` to grab transfers."""

    query = """
    query ($first: Int!, $filter: TransferFilter, $order: [TransfersOrderBy!]!) {
        transfers(first: $first, filter: $filter, orderBy: $order) {
            nodes {
                id
                from
                to
                amount
                extrinsicId
                blockNumber
            }
        }
    }
    """
    variables = {
        "first": max_records,
        "filter": {
            "or": [
                {"from": {"equalTo": wallet_address}},
                {"to": {"equalTo": wallet_address}},
            ]
        },
        "order": "BLOCK_NUMBER_DESC",
    }
    resp = requests.post(
        api_url,
        json={"query": query, "variables": variables},
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    nodes = data.get("data", {}).get("transfers", {}).get("nodes", [])
    if not nodes:
        print(f"[warning] No transfers returned for {wallet_address}")
    return nodes


def infer_pledges_from_transfers(
    contributors: Sequence[Recipient],
    transfers: Sequence[dict],
    funding_address: str,
    min_block: int | None,
    max_block: int | None,
) -> dict[str, float]:
    target_set = {item.address for item in contributors}
    contributions = {addr: 0.0 for addr in target_set}
    for transfer in transfers:
        block = int(transfer.get("blockNumber", 0))
        if min_block and block < min_block:
            continue
        if max_block and block > max_block:
            continue
        if transfer.get("to") != funding_address:
            continue
        sender = transfer.get("from")
        if sender not in target_set:
            continue
        amount_raw = transfer.get("amount", "0")
        try:
            amount_tao = int(amount_raw) / RAO_PER_TAO
        except (ValueError, TypeError):
            amount_tao = float(amount_raw)
        contributions[sender] += amount_tao
    return contributions


def human(amount: Number) -> str:
    return f"{amount:.6f}"


class AlphaDistributor:
    def __init__(self, config: argparse.Namespace, recipients: Sequence[Recipient]):
        self.config = config
        self.recipients: List[Recipient] = list(recipients)
        self.wallet = bt.wallet(name=config.wallet_name, hotkey=config.wallet_hotkey)
        self.subtensor = bt.subtensor(network=config.network)

    def run(self) -> dict:
        summary = {
            "network": self.config.network,
            "netuid": self.config.netuid,
            "wallet": self.wallet.name,
            "hotkey": self.wallet.hotkey.ss58_address,
            "alpha_pool": self.config.alpha_pool,
            "transfer_fee_tao": self.config.transfer_fee_tao,
            "reserve_alpha": self.config.reserve_alpha,
            "dry_run": self.config.dry_run,
        }
        total_pledged = sum(r.pledged_tao for r in self.recipients)
        summary["total_pledged_detected"] = total_pledged

        if abs(total_pledged - self.config.total_raised) > 1e-6:
            print(
                f"[warning] pledged total ({human(total_pledged)}) "
                f"does not match --total-raised ({human(self.config.total_raised)})"
            )

        total_fee_budget = self.config.transfer_fee_tao * len(self.recipients)
        distributable_alpha = (
            self.config.alpha_pool - total_fee_budget - self.config.reserve_alpha
        )
        if distributable_alpha <= 0:
            raise ValueError(
                "Nothing left to distribute after subtracting gas/reserve. "
                "Increase alpha pool or reduce fees."
            )
        summary["distributable_alpha"] = distributable_alpha

        subnet_snapshot = self._summarize_subnet()
        if not subnet_snapshot["transfers_enabled"]:
            raise ValueError(
                "TransferToggle is off for this subnet. Enable transfers before distributing alpha."
            )
        summary["subnet"] = subnet_snapshot

        self._validate_hotkey_stake(distributable_alpha)
        self._compute_shares(total_pledged, distributable_alpha)

        if self.config.dry_run:
            print("[info] Dry run enabled; no on-chain transactions will be sent.")
        else:
            print(
                f"[info] Distributing {human(distributable_alpha)} alpha across "
                f"{len(self.recipients)} recipients."
            )
        successes = 0
        failures = 0
        skipped = 0
        for recipient in self.recipients:
            if recipient.alpha_amount < self.config.min_payout:
                recipient.status = "skipped-small"
                skipped += 1
                continue
            if self.config.dry_run:
                recipient.status = "dry-run"
                continue
            ok = self._transfer_with_retry(recipient)
            if ok:
                successes += 1
            else:
                failures += 1

        summary.update(
            {
                "successes": successes,
                "failures": failures,
                "skipped": skipped,
            }
        )
        self._write_report(summary)
        return summary

    def _compute_shares(self, total_pledged: Number, distributable_alpha: Number) -> None:
        if total_pledged <= 0:
            raise ValueError("Total pledged TAO must be greater than zero.")
        for recipient in self.recipients:
            recipient.share = recipient.pledged_tao / total_pledged
            recipient.alpha_amount = recipient.share * distributable_alpha
            print(
                f"[plan] {recipient.address} | pledge={human(recipient.pledged_tao)} "
                f"share={human(recipient.share)} alpha={human(recipient.alpha_amount)}"
            )

    def _validate_hotkey_stake(self, distributable_alpha: Number) -> None:
        current = self.subtensor.get_stake_for_hotkey(
            hotkey_ss58=self.wallet.hotkey.ss58_address, netuid=self.config.netuid
        )
        available = current.tao
        if available + 1e-9 < (distributable_alpha + self.config.reserve_alpha):
            raise ValueError(
                f"Hotkey stake ({human(available)}) is below required distribution "
                f"amount {human(distributable_alpha + self.config.reserve_alpha)}."
            )
        print(
            f"[info] Hotkey stake on netuid {self.config.netuid}: "
            f"{human(available)} alpha/TAO"
        )

    def _transfer_with_retry(self, recipient: Recipient) -> bool:
        delay = self.config.initial_backoff
        amount = Balance.from_tao(recipient.alpha_amount)
        for attempt in range(1, self.config.max_retries + 1):
            recipient.attempts = attempt
            try:
                success = self.subtensor.transfer_stake(
                    wallet=self.wallet,
                    destination_coldkey_ss58=recipient.address,
                    hotkey_ss58=self.wallet.hotkey.ss58_address,
                    origin_netuid=self.config.netuid,
                    destination_netuid=self.config.netuid,
                    amount=amount,
                    wait_for_inclusion=True,
                    wait_for_finalization=self.config.wait_finalization,
                )
                if success:
                    recipient.status = "transferred"
                    print(
                        f"[ok] {recipient.address} <- {human(recipient.alpha_amount)} "
                        f"(attempt {attempt})"
                    )
                    return True
                recipient.error = "Chain rejected transfer."
                print(
                    f"[warn] Transfer rejected for {recipient.address} "
                    f"(attempt {attempt}); retrying..."
                )
            except Exception as exc:  # noqa: BLE001
                recipient.error = str(exc)
                print(
                    f"[error] {recipient.address} transfer failed on attempt {attempt}: "
                    f"{recipient.error}"
                )
            time.sleep(delay)
            delay *= 2

        recipient.status = "failed"
        print(f"[fail] Exhausted retries for {recipient.address}")
        return False

    def _write_report(self, summary: dict) -> None:
        report_payload = {
            "summary": summary,
            "recipients": [recipient.to_dict() for recipient in self.recipients],
        }
        self.config.report_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.report_path.write_text(json.dumps(report_payload, indent=2))
        print(f"[info] Report saved to {self.config.report_path}")

    def _summarize_subnet(self) -> dict[str, Any]:
        dynamic_info = self.subtensor.subnet(netuid=self.config.netuid)
        if dynamic_info is None:
            raise ValueError(f"Subnet {self.config.netuid} not found on {self.config.network}.")
        hyperparams = self.subtensor.get_subnet_hyperparameters(netuid=self.config.netuid)
        snapshot = serialize_subnet_snapshot(dynamic_info, hyperparams)
        price = snapshot["price_tao"]
        price_str = f"{price:.9f}" if price is not None else "unknown"
        print(
            "[info] Subnet snapshot "
            f"netuid={snapshot['netuid']} symbol={snapshot['symbol']} "
            f"price={price_str} tempo={snapshot['tempo']}"
        )
        return snapshot


def prepare_recipients(args: argparse.Namespace) -> List[Recipient]:
    recipients: List[Recipient]
    needs_inference = False

    if args.recipients_file:
        recipients, needs_inference = load_recipients(args.recipients_file)
    elif args.contributors_file:
        recipients = load_contributors(args.contributors_file)
        needs_inference = True
    else:
        raise ValueError(
            "Provide --recipients-file (with optional pledged_tao) or --contributors-file."
        )

    if needs_inference:
        if not args.funding_address:
            raise ValueError(
                "Funding address is required to infer pledged amounts (use --funding-address)."
            )
        transfers = fetch_transfers_for_wallet(
            api_url=args.transfers_api_url,
            wallet_address=args.funding_address,
            max_records=args.max_transfer_records,
        )
        contributions = infer_pledges_from_transfers(
            contributors=recipients,
            transfers=transfers,
            funding_address=args.funding_address,
            min_block=args.min_block,
            max_block=args.max_block,
        )
        for recipient in recipients:
            recipient.pledged_tao = contributions.get(recipient.address, 0.0)
        total_detected = sum(r.pledged_tao for r in recipients)
        if total_detected == 0:
            raise ValueError(
                "No matching transfers found for the supplied contributors. "
                "Confirm the funding address and block range."
            )
        print(
            f"[info] Inferred {len(recipients)} contributor pledges worth "
            f"{human(total_detected)} TAO from funding coldkey {args.funding_address}"
        )

    return recipients


def main() -> int:
    args = parse_args()
    recipients = prepare_recipients(args)
    try:
        distributor = AlphaDistributor(args, recipients)
        summary = distributor.run()
    except Exception as exc:  # noqa: BLE001
        print(f"[fatal] {exc}")
        return 1

    print(
        f"[done] Successes={summary['successes']} "
        f"Failures={summary['failures']} Skipped={summary['skipped']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

