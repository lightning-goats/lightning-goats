import asyncio
import threading

import client
import herd

with herd.make_server("127.0.0.1", 0, herd.app, handler_class=herd.Handler) as s:
    threading.Thread(target=s.serve_forever, daemon=True).start()
    asyncio.run(client.check("http://127.0.0.1:" + str(s.server_port)))
    s.shutdown()
