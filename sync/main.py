import argparse
import os
import re
import shutil
import sys
import tempfile
import traceback
from pathlib import Path
from urllib.parse import urlsplit

from web3 import Web3

from allocations import config
from sync import chain, write


def run() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m sync", description="Fill a vault's config with the numbers that can be read from the chain."
    )
    parser.add_argument("vault", help="a vault in config/vaults, e.g. yvusd")
    parser.add_argument("--dry-run", action="store_true", help="show what would change and write nothing")
    parser.add_argument("--block", type=int, help="read at this block instead of the latest")
    args = parser.parse_args()

    url = os.environ.get("ETH_RPC_URL", "").strip().strip("\"'")  # docker --env-file keeps the quotes
    if not url:
        parser.exit(2, "error: set ETH_RPC_URL\n")
    path = config.CONFIG_DIR / "vaults" / f"{args.vault.lower()}.yaml"
    try:
        vault = config.load(args.vault).vault
        read = chain.read(Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 60})), vault, args.block)
        old = path.read_text()
        wanted = write.values(vault, read)
        new = write.apply(old, wanted, path.name)
        write.check(old, new, wanted, path.name)
        _loads(args.vault, new)
    except (config.ConfigError, chain.SyncError, write.WriteError) as e:
        parser.exit(2, f"error: {e}\n")
    except Exception:  # the RPC, mostly. Its URL holds a key, so it's never printed
        sys.stderr.write(_without_urls(traceback.format_exc(), url))
        parser.exit(2, "error: sync failed, nothing written\n")

    print(f"{vault.name} at block {read.block:,} · {read.time:%Y-%m-%d %H:%M} UTC")
    print("\n".join(write.changes(old, wanted)))
    if args.dry_run:
        print("Dry run: nothing written.")
    else:
        path.write_text(new)


def _loads(vault: str, text: str) -> None:
    """Raises ConfigError if the checker wouldn't load the vault's file with this text."""
    real = config.CONFIG_DIR
    with tempfile.TemporaryDirectory() as tmp:
        config.CONFIG_DIR = Path(shutil.copytree(real, Path(tmp) / "config"))
        try:
            (config.CONFIG_DIR / "vaults" / f"{vault.lower()}.yaml").write_text(text)
            config.load(vault)
        finally:
            config.CONFIG_DIR = real


def _without_urls(text: str, url: str) -> str:
    """The text with the RPC's URL taken out, also where an error only quotes a part of it."""
    parts = urlsplit(url)
    pieces = {
        url,
        parts.netloc,
        parts.hostname or "",
        parts.path,
        parts.query,
        parts.username or "",
        parts.password or "",
    }
    pieces |= {piece for piece in re.split(r"[/?&=]", f"{parts.path}?{parts.query}") if len(piece) >= 8}  # the key
    for piece in sorted(pieces, key=len, reverse=True):
        if len(piece) > 3:
            text = text.replace(piece, "<rpc>")
    return re.sub(r"\S+://\S+", "<rpc>", text)
