"""Stream a flat V3 physical recording from a separate producer, resuming by ACK."""
import argparse
from contextlib import ExitStack
import json
import time
import urllib.request
from pathlib import Path


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("endpoint")
    cli.add_argument("recording",type=Path)
    cli.add_argument("--ws",action="store_true")
    args=cli.parse_args()
    url=args.endpoint
    rows=[]
    for seq,line in enumerate(args.recording.read_text(encoding="utf-8-sig").splitlines()):
        values=json.loads(line)
        stamp=values.pop("time_s")
        rows.append(dict(sequence=seq,time_s=stamp,values=values))
    failures=0
    while True:
        stack=ExitStack()
        socket=None
        try:
            with urllib.request.urlopen(url,timeout=5) as response:
                index=json.load(response)["stream"]["next_seq"]
            if args.ws:
                from websockets.sync.client import connect
                socket=stack.enter_context(connect(url.replace("http","ws",1),proxy=None,open_timeout=5))
            for i in range(index,len(rows)):
                if i>index:
                    time.sleep(rows[i]["time_s"]-rows[i-1]["time_s"])
                data=json.dumps(rows[i])
                if socket:
                    socket.send(data)
                    ack=json.loads(socket.recv(timeout=5))
                else:
                    req=urllib.request.Request(url,data.encode(),{"Content-Type":"application/json"})
                    with urllib.request.urlopen(req,timeout=5) as response:
                        ack=json.load(response)
                if "detail" in ack:
                    raise ValueError(ack["detail"])
                print(i,ack["next_seq"],flush=True)
                failures=0
            break
        except Exception as exc:
            from websockets.exceptions import ConnectionClosed
            if not isinstance(exc,(ConnectionClosed,OSError)) or failures>=5:
                raise
            failures+=1
            time.sleep(1)
        finally:
            stack.close()


if __name__=="__main__":
    main()
