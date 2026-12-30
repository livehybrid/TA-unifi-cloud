"""Rewrite tools/weekly_requirements.txt: requests and its runtime dependencies at their latest
PyPI versions, each with the sha256 of every wheel of that version. Run by hand, review the diff."""
import json
import urllib.request

PACKAGES = ["requests", "urllib3", "idna", "certifi", "charset-normalizer"]
HEADER = """# Exact, hash-pinned packages for tools/weekly_local_check.sh (installed with --require-hashes
# --no-deps --only-binary :all:). Every wheel of each version is listed so any platform matches.
# Refresh: tools/pin_weekly_requirements.py.
"""


def main():
    blocks = []
    for name in PACKAGES:
        info = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{name}/json", timeout=60))
        version = info["info"]["version"]
        hashes = sorted(f["digests"]["sha256"] for f in info["releases"][version] if f["packagetype"] == "bdist_wheel")
        blocks.append(f"{name}=={version} \\\n" + " \\\n".join(f"    --hash=sha256:{h}" for h in hashes))
    with open("tools/weekly_requirements.txt", "w") as f:
        f.write(HEADER + "\n".join(blocks) + "\n")


if __name__ == "__main__":
    main()
