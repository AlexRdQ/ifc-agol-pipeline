"""Run the IFC -> SLPK -> ArcGIS Online pipeline.

    python main_ifc_to_slpk.py [--run-mode full|process-only|build-only|build-and-publish|publish-only] [--fresh-start]

Settings: $PIPELINE_SETTINGS (or src/config/settings.yaml). Secrets: environment / .env.
"""

import argparse
import os
import sys
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

# mode -> (process IFCs, build SLPKs, publish, label)
RUN_MODES = {
    "full": (True, True, True, "Full"),
    "process-only": (True, False, False, "Process Only"),
    "build-only": (False, True, False, "Build Only"),
    "build-and-publish": (False, True, True, "Build & Publish"),
    "publish-only": (False, False, True, "Publish Only"),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-mode", choices=RUN_MODES, default="full")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--fresh-start", action="store_true",
                        help="delete caches, group GDBs, staged SLPKs and state first (every IFC is converted again)")
    args = parser.parse_args()
    process, build, publish, label = RUN_MODES[args.run_mode]

    # The run id names the log file, so it must exist before logging is configured.
    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    os.environ.update(PIPELINE_RUN_ID=run_id, PIPELINE_RUN_TYPE=label)
    from utils.logger import setup_logging

    setup_logging(args.log_level)
    from etl.ifc_to_slpk.pipeline import IFCPipeline

    if args.fresh_start:
        IFCPipeline.reset_state()
    IFCPipeline().run(process_ifcs=process, build_slpk=build, publish=publish, run_type=label, run_id=run_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
