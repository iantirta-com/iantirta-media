2
import pytest
from concurrent.futures import ThreadPoolExecutor, as_completed
from rich import inspect
from iantirta.media import BaseHTTP, __version__

pytestmark = pytest.mark.manual

@pytest.fixture
def client():
    return BaseHTTP()


def test_headers_retry_after(client):
    # Using lrclib http headers retry-after limit
    # since it has docs for how many limit per ip uses per minute.
    client.session.headers["Lrclib-Client"] = f'iantirta.media ({__version__}) https://iantirta.com'
    client.session.headers['Lrclib-App-Id'] = '4MctqNgAeIZ_dt8u6P8qPbyz7U-OqrSdJAWRj79dMmU'
    url = "https://lrclib.net/api/search?q=still+alive"
    inspect(client.session.headers)

    def fetch():
        res = client.request("get", url)
        return res

    index = 0
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(fetch) for i in range(181)]

        for future in as_completed(futures):
            try:
                res = future.result()
                print(f"Request {index}: {res}")
            except Exception as e:
                inspect(e.response)
                print(f"Failed {index}")
                for f in futures:
                    f.cancel()
                break
            finally:
                index += 1


if __name__ == "__main__":
    import sys
    import logging
    from iantirta.telemetry import netsvc
    netsvc.setup_logger("iantirta", default_level=logging.DEBUG)
    sys.exit(pytest.main(['-v', '-s', __file__]))
