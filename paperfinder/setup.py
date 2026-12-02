"""Initialize a workspace and optionally download the public DBLP snapshot."""
import gzip
import hashlib
import re
import shutil
import subprocess

from .dblp_snapshot import DTD_FILENAME, default_snapshot

DBLP_XML = "https://dblp.org/xml"
DTD_ARCHIVE = "https://drops.dagstuhl.de/storage/artifacts/dblp/xml"


def choose(value, question):
    if value is not None:
        return value
    try:
        return input(question + " [y/N] ").strip().casefold() in ("y", "yes")
    except EOFError:
        return False


def curl(url, proxy, *options, capture=False):
    executable = shutil.which("curl")
    if not executable:
        raise ValueError("Install curl to download DBLP, or place a snapshot and its DTD in data/.")
    args = [executable, "--fail", "--location", "--proto", "=https", "--proto-redir", "=https",
            "--connect-timeout", "15", "--show-error"]
    if proxy:
        args += ["--proxy", proxy]
    try:
        return subprocess.run([*args, *options, url], check=True, capture_output=capture).stdout
    except subprocess.CalledProcessError as error:
        raise ValueError(f"DBLP download stopped (curl exit {error.returncode}). "
                         "Run setup again to resume the partial archive.") from error


def companion_name(archive):
    opener = gzip.open if archive.name.endswith((".gz", ".gz.part")) else open
    with opener(archive, "rb") as stream:
        header = stream.read(4096)
    declared = re.search(rb"""<!DOCTYPE\s+dblp\s+SYSTEM\s+['"]([^'"]+)['"]""", header)
    if not declared or not DTD_FILENAME.fullmatch(declared[1].decode("ascii")):
        raise ValueError("The snapshot does not declare a recognized DBLP companion DTD.")
    return declared[1].decode("ascii")


def download_schema(archive, proxy):
    name = companion_name(archive)
    target = archive.with_name(name)
    if target.is_file():
        return
    url = f"{DBLP_XML}/{name}" if name == "dblp.dtd" else f"{DTD_ARCHIVE}/{name[5:9]}/{name}"
    pending = target.with_suffix(".dtd.part")
    curl(url, proxy, "--silent", "--max-time", "60", "--output", str(pending))
    if b"<!ELEMENT dblp" not in pending.read_bytes():
        raise ValueError("DBLP did not return the expected XML schema.")
    pending.replace(target)


def matches_checksum(path, expected):
    if not path.is_file():
        return False
    digest = hashlib.md5()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected


def download_snapshot(directory, proxy=None):
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / "dblp.xml.gz"
    pending = directory / "dblp.xml.gz.part"
    expected_file = directory / "dblp.xml.gz.part.md5"
    checksum = curl(f"{DBLP_XML}/dblp.xml.gz.md5", proxy, "--silent", "--max-time", "60", capture=True)
    match = re.match(rb"([0-9a-fA-F]{32})\b", checksum.strip())
    if not match:
        raise ValueError("DBLP did not return a valid checksum for the XML archive.")
    expected = match[1].decode("ascii").lower()
    if pending.exists() and (not expected_file.exists() or expected_file.read_text().strip() != expected):
        # A newer daily release cannot be resumed from an older release's bytes.
        pending.unlink()
    expected_file.write_text(expected + "\n")
    if not matches_checksum(pending, expected):
        curl(f"{DBLP_XML}/dblp.xml.gz", proxy, "--speed-limit", "8192", "--speed-time", "60",
             "--continue-at", "-", "--output", str(pending))
        if not matches_checksum(pending, expected):
            pending.unlink(missing_ok=True)
            raise ValueError("The archive did not match DBLP's checksum. Run setup again to fetch the current release.")
    download_schema(pending, proxy)
    pending.replace(archive)
    expected_file.unlink()
    return archive


def setup(store, directory, *, offline=False, proxy=None, download_dblp=None, example_sources=None):
    if offline and download_dblp:
        raise ValueError("DBLP download requires an internet connection.")
    store.seed_sources(examples=choose(example_sources, "Add example computer science sources?"))
    existing = default_snapshot(directory)
    if existing:
        name = companion_name(existing)
        if not (directory / name).is_file():
            if not offline and choose(download_dblp, f"Download the missing {name} schema for the local snapshot?"):
                download_schema(existing, proxy)
            else:
                print(f"Place the companion {name} next to the snapshot before searching it.")
        print(f"DBLP snapshot: {existing}")
    elif not offline and choose(download_dblp, "Download the offline DBLP snapshot (about 1 GiB)?"):
        print(f"Verified DBLP snapshot: {download_snapshot(directory, proxy)}")
    print(f"Workspace database: {store.path}")
    print("Start PaperFinder with: python -m paperfinder serve")
    print("Open http://127.0.0.1:8765 on this machine, or use its network address from another device.")
