"""Runs the paper checks every 5 minutes inside one GitHub Actions job, then starts its own successor.

GitHub's built-in schedule is unreliable for 5-minute runs (it can lag by an hour or skip runs), so one
job loops for about 5.5 hours (GitHub stops jobs at 6 hours), pushing results every 10 minutes, and
then triggers the next run itself. The hourly schedule in paper.yml is only a backup that restarts the
loop if the chain ever breaks. Paper only: nothing here places a trade.
"""
import os
import subprocess
import sys
import time

RUN_FOR = float(os.environ.get("RUN_MINUTES") or 330) * 60   # seconds before handing over to the next run
EVERY = 300               # one check every 5 minutes
PUSH_EVERY = 2            # push every 2nd check (GitHub Pages allows about 10 rebuilds an hour)
START = time.time()


def sh(cmd):
    print(f"$ {cmd}", flush=True)
    return subprocess.run(cmd, shell=True).returncode


def check():
    # each exchange on its own: one failing never stops the others
    sh(f"{sys.executable} paper.py")
    sh(f"{sys.executable} us_paper.py kalshi")
    sh(f"{sys.executable} us_paper.py pmus")
    sh(f"{sys.executable} tracker.py report && cp dashboard.html docs/index.html")


def save(push):
    sh("if [ -f data/paper_log.txt ]; then tail -n 3000 data/paper_log.txt > data/log.tmp && mv data/log.tmp data/paper_log.txt; fi")
    sh("git add data docs && git rm --cached -q --ignore-unmatch data/paper_trades.csv data/report.txt")
    sh('git diff --cached --quiet || git commit -q -m "paper check $(date -u +%Y-%m-%dT%H:%MZ)"')
    if push:
        for _ in range(3):
            if sh("git pull -q --rebase -X theirs && git push -q") == 0:
                return
            sh("git rebase --abort 2>/dev/null || true")
            time.sleep(5)


def main():
    sh('git config user.name "paper-bot" && git config user.email "paper-bot@users.noreply.github.com"')
    n = 0
    while True:
        check()
        n += 1
        last = time.time() - START > RUN_FOR
        save(push=last or n % PUSH_EVERY == 0)
        if last:
            break
        # sleep to the next 5-minute mark
        time.sleep(max(30, EVERY - (time.time() % EVERY)))
    # hand over, unless this run ended early (then the hourly backup restarts it, avoiding a fast loop)
    if time.time() - START > min(1800, 0.8 * RUN_FOR) and os.environ.get("GH_TOKEN"):
        sh("gh workflow run paper.yml --ref main")


if __name__ == "__main__":
    main()
