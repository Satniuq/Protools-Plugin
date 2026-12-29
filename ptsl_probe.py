"""Read the open Pro Tools session name and track identities through PTSL."""

import sys

import grpc
from ptsl import PTSL_pb2 as protocol
from ptsl import open_engine
from ptsl.errors import CommandError


def main():
    try:
        with open_engine(
            company_name="HUI Test Project",
            application_name="Session Read Probe",
        ) as engine:
            print(f"Session: {engine.session_name()}")
            for track in engine.track_list():
                track_type = protocol.TrackType.Name(track.type)
                print(f"{track.name}\t{track_type}\t{track.id}")
    except grpc.RpcError as error:
        print(f"PTSL connection failed ({error.code().name}): {error.details()}", file=sys.stderr)
        return 1
    except CommandError as error:
        print(f"Pro Tools rejected the PTSL query: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
