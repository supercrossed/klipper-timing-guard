#!/usr/bin/env python3
# Build the analysis comment for a "Timer too close" report issue
#
# Copyright (C) 2026  supercrossed
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Usage: ttc_issue_bot.py BODY_FILE OUT_FILE

BODY_FILE holds the issue (or comment) text.  Every GitHub attachment link
in it that looks like a log (.log, .txt, .gz, .zip) is downloaded (size
capped) and analyzed with ttc_analyze.py; the Markdown comment is written to
OUT_FILE.  Writes nothing (and exits 0) when the text has no log link.
"""
import os, re, sys, tempfile, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ttc_analyze  # noqa: E402

MAX_BYTES = 150 * 1024 * 1024
MAX_FILES = 3
# Only files uploaded to GitHub itself are fetched
URL_RE = re.compile(
    r"https://github\.com/(?:user-attachments/files|[\w.-]+/[\w.-]+/files)"
    r"/\d+/[\w.%()+-]+")
LOG_EXT = (".log", ".txt", ".gz", ".zip")


def find_links(text):
    out = []
    for url in URL_RE.findall(text):
        name = url.rsplit("/", 1)[-1].lower()
        if name.endswith(LOG_EXT) and url not in out:
            out.append(url)
    return out[:MAX_FILES]


def download(url, folder):
    name = re.sub(r"[^\w.-]", "_", url.rsplit("/", 1)[-1])
    path = os.path.join(folder, name)
    req = urllib.request.Request(url, headers={"User-Agent": "ttc-bot"})
    total = 0
    with urllib.request.urlopen(req, timeout=120) as r, open(path, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_BYTES:
                raise ValueError("file larger than %d MB"
                                 % (MAX_BYTES >> 20,))
            f.write(chunk)
    return path, name


def build_comment(text):
    links = find_links(text)
    if not links:
        return None
    repo = os.environ.get("GITHUB_REPOSITORY",
                          "supercrossed/klipper-timing-guard")
    parts = ["Automatic analysis of the attached log%s (timing_verdict"
             " from [klipper-timing-guard](https://github.com/%s). It reads"
             " the per-second"
             " link statistics Klipper writes to klippy.log; a human will"
             " look at it as well.\n" % ("s" if len(links) > 1 else "",
                                          repo)]
    with tempfile.TemporaryDirectory() as tmp:
        for url in links:
            try:
                path, name = download(url, tmp)
                report = ttc_analyze.analyze(path, md=True)
            except Exception as e:
                parts.append("**%s**: could not be analyzed (%s). Please"
                             " attach the plain `klippy.log`, gzipped or"
                             " zipped.\n" % (url.rsplit("/", 1)[-1], e))
                continue
            parts.append(report.replace(
                "## klippy.log analysis: %s" % (os.path.basename(path),),
                "## %s" % (name,), 1))
    parts.append("\n---\nWhat the causes mean: *link saturated* - more data"
                 " than the USB/CAN/UART link carries, the send queue grows"
                 " until a command is late; *link errors* - retransmits or"
                 " corrupt data; *host stall* - the computer running Klipper"
                 " paused; *MCU overloaded* - more steps per second than the"
                 " chip can execute.")
    return "\n".join(parts)


def main():
    body_file, out_file = sys.argv[1], sys.argv[2]
    with open(body_file, errors="replace") as f:
        text = f.read()
    comment = build_comment(text)
    if comment is None:
        return 0
    if len(comment) > 60000:
        comment = comment[:60000] + "\n\n(truncated)"
    with open(out_file, "w") as f:
        f.write(comment)
    return 0


if __name__ == "__main__":
    sys.exit(main())
