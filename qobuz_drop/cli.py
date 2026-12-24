import argparse
import os
import sys
import time

from . import __version__
from .core import Processor, Store, scan
from .server import serve


def main(argv=None):
    ap = argparse.ArgumentParser(prog="qobuz-drop", description="Download your Qobuz purchases on Linux.")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--no-browser", action="store_true", help="do not open the web page")
    ap.add_argument("--list", action="store_true", help="print what is waiting and exit")
    ap.add_argument(
        "--once", action="store_true", help="process every finished, new Qobuz download once, without the web page"
    )
    ap.add_argument("--index", metavar="FOLDER", help="record the Qobuz files below FOLDER as already downloaded")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)
    store = Store()
    if args.index:
        if not os.path.isdir(args.index):
            ap.error(f"{args.index} is not a folder")
        new, known, without = store.library.add_folder(os.path.abspath(args.index), "index")
        print(f"{new} new, {known} already known, {without} without a Qobuz track id; {store.library.count()} in total")
        return 0
    if args.list or args.once:
        cands = scan(store)
        todo = [
            c
            for c in cands
            if c["qobuz"] and not c["done"] and not c["duplicate_of"] and not c["unfinished"] and not c["broken"]
        ]
        for c in cands:
            state = (
                "done"
                if c["done"]
                else "duplicate"
                if c["duplicate_of"]
                else "unfinished"
                if c["unfinished"]
                else "broken"
                if c["broken"]
                else "new"
                if c["qobuz"]
                else "not Qobuz"
            )
            print(f"{state:10} {c['kind']:6} {c['tracks']:3} tracks  {c['target']}  <- {c['path']}")
        if args.list:
            return 0
        if store.claim() is not None:
            print("qobuz-drop is already running; use its page, or stop it first", file=sys.stderr)
            return 1
        proc = Processor(store, print)
        jobs = [proc.enqueue(c) for c in todo]
        while any(j.status in ("queued", "running") for j in jobs):
            time.sleep(0.5)
        return 1 if any(j.status == "failed" for j in jobs) else 0
    serve(args.port, not args.no_browser)
    return 0


if __name__ == "__main__":
    sys.exit(main())
