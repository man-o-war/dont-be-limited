import socket
import sys

import uvicorn


if __name__ == "__main__":
    factory, descriptor = sys.argv[1:]
    with socket.socket(fileno=int(descriptor)) as listener:
        config = uvicorn.Config(factory, factory=True, loop="asyncio")
        uvicorn.Server(config).run(sockets=[listener])
