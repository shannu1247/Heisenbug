import asyncio
import threading
import time

from zoo import work


def test_background_job_finishes():
    done = threading.Event()
    threading.Thread(target=lambda: (work.hash_job(), done.set())).start()
    time.sleep(0.15)  # bug: waits a fixed time instead of done.wait()
    assert done.is_set()


def test_async_job_finishes():
    async def main():
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(None, work.hash_job)
        await asyncio.sleep(0.15)  # bug: fixed sleep instead of awaiting the future
        ok = fut.done()
        await fut
        return ok

    assert asyncio.run(main())


def test_render_is_fast():
    t0 = time.perf_counter()
    work.busy()
    assert time.perf_counter() - t0 < 0.12


def test_cache_entry_still_fresh():
    cache = work.TTLCache(ttl=0.12)
    cache.set("k", "v")
    work.busy()
    assert cache.get("k") == "v"
