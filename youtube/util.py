import settings
import socks, sockshandler
import gzip
try:
    import brotli
    have_brotli = True
except ImportError:
    have_brotli = False
import urllib.parse
import re
import time
import os
import json
import gevent
import gevent.queue
import gevent.lock
import collections
import stem
import stem.control
import traceback
if settings.use_httpx:
    import http.cookiejar
    import httpx
    import copy

import cachetools.func
import copy
from datetime import datetime

# The trouble with the requests library: It ships its own certificate bundle via certifi
#  instead of using the system certificate store, meaning self-signed certificates
#  configured by the user will not work. Some draconian networks block TLS unless a corporate
#  certificate is installed on the system. Additionally, some users install a self signed cert
#  in order to use programs to modify or monitor requests made by programs on the system.

# Finally, certificates expire and need to be updated, or are sometimes revoked. Sometimes
#  certificate authorites go rogue and need to be untrusted. Since we are going through Tor exit nodes,
#  this becomes all the more important. A rogue CA could issue a fake certificate for accounts.google.com, and a
#  malicious exit node could use this to decrypt traffic when logging in and retrieve passwords. Examples:
#   https://www.engadget.com/2015/10/29/google-warns-symantec-over-certificates/
#   https://nakedsecurity.sophos.com/2013/12/09/serious-security-google-finds-fake-but-trusted-ssl-certificates-for-its-domains-made-in-france/

# In the requests documentation it says:
#    "Before version 2.16, Requests bundled a set of root CAs that it trusted, sourced from the Mozilla trust store.
#     The certificates were only updated once for each Requests version. When certifi was not installed,
#     this led to extremely out-of-date certificate bundles when using significantly older versions of Requests.
#     For the sake of security we recommend upgrading certifi frequently!"
#   (http://docs.python-requests.org/en/master/user/advanced/#ca-certificates)

# Expecting users to remember to manually update certifi on Linux isn't reasonable in my view.
#  On windows, this is even worse since I am distributing all dependencies. This program is not
#  updated frequently, and using requests would lead to outdated certificates. Certificates
#  should be updated with OS updates, instead of thousands of developers of different programs
#  being expected to do this correctly 100% of the time.

# There is hope that this might be fixed eventually:
#   https://github.com/kennethreitz/requests/issues/2966

# Until then, I will use a mix of urllib3 and urllib.
import urllib3
import urllib3.contrib.socks

URL_ORIGIN = "/https://www.youtube.com"

# re-use connectios
MAX_CONNECTIONS_PER_HOST = 1


class PoolManager:
    def __init__(self):
        self.proxy_url = {}
        self.old_connection_pool = None
        self.connection_pool = self.create_pool_manager()
        self.new_pool_lock = gevent.lock.BoundedSemaphore(1)
        self.pool_refresh_time = time.monotonic()

        settings.add_setting_changed_hook(
            'use_proxy',
            lambda old_val, new_val: self.refresh_connection_pool(),
        )
        settings.add_setting_changed_hook(
            'proxy_url',
            lambda old_val, new_val: self.refresh_connection_pool(),
        )

    def create_pool_manager(self):
        connection_pool = None
        if settings.use_proxy == 1:
            try:
                url = settings.proxy_url.strip() if settings.proxy_url.strip().endswith('/') else settings.proxy_url.strip() + '/'
                url_match = re.search(r'(?P<protocol>http|https|socks5|socks5h)://(?:(?P<auth>.+)@)?(?P<host>(?:[0-9]{1,3}\.){3}[0-9]{1,3})(?::(?P<port>\d{1,5}))?/?$', url)
                self.proxy_url = {
                    'url': url, 'protocol': url_match.group('protocol'),
                    'auth': url_match.group('auth'), 'host': url_match.group('host'),
                    'port': url_match.group('port'),}
                if 'socks' in self.proxy_url['protocol']:
                    connection_pool = urllib3.contrib.socks.SOCKSProxyManager(self.proxy_url['url'], cert_reqs = 'CERT_REQUIRED', maxsize = MAX_CONNECTIONS_PER_HOST)
                else:
                    connection_pool = urllib3.ProxyManager(self.proxy_url['url'], cert_reqs = 'CERT_REQUIRED')
                # proxy_test_timeout = 10
                # connection_pool.request('GET', f"{self.proxy_url['host']}:{self.proxy_url['port']}", timeout=proxy_test_timeout, retries=0) # 'https://www.example.com'
            except Exception as e:
                print(e)
                self.proxy_url = {}
                connection_pool = urllib3.PoolManager(cert_reqs = 'CERT_REQUIRED', maxsize = MAX_CONNECTIONS_PER_HOST)
        else:
            self.proxy_url = {}
            connection_pool = urllib3.PoolManager(cert_reqs = 'CERT_REQUIRED', maxsize = MAX_CONNECTIONS_PER_HOST)
        return connection_pool

    def refresh_connection_pool(self):
        reset_visitor_data_po_token() # new connection_pool require a new visitorData/poToken

        self.connection_pool.clear()

        # Keep a reference for 5 min to avoid it getting garbage collected
        # while sockets still in use
        self.old_connection_pool = self.connection_pool

        self.new_pool_lock.acquire()
        print('Warning: Creating new pool manager.')
        self.connection_pool = self.create_pool_manager()
        self.new_pool_lock.release()
        self.pool_refresh_time = time.monotonic()

    def get_connection_pool(self):
        current_time = time.monotonic()

        # use settings.add_setting_changed_hook instead
        # if (self.proxy_url['url'] == None and settings.use_proxy != 0
            # or self.proxy_url['url'] and self.proxy_url['url'] != f"{settings.proxy_url.strip()}"):
            # self.refresh_connection_pool()

        # close old pool after 5 minutes
        if self.old_connection_pool and current_time - self.pool_refresh_time > 300:
            self.old_connection_pool = None

        return self.connection_pool

    def is_proxy_pool(self):
        return isinstance(self.connection_pool, urllib3.poolmanager.ProxyManager)

pool_manager = PoolManager()


if settings.use_httpx:
    cookiejar_file = os.path.join(settings.data_dir, 'cookies.txt')
    cookiejar = http.cookiejar.LWPCookieJar(filename=cookiejar_file)
    if settings.route_tor == 0:
        if pool_manager.is_proxy_pool():
            httpx_client = httpx.Client(http2=True, follow_redirects=True, max_redirects=10, cookies=cookiejar, proxy=pool_manager.proxy_url['url'])
        else:
            httpx_client = httpx.Client(http2=True, follow_redirects=True, max_redirects=10, cookies=cookiejar)
    else:
        httpx_client = httpx.Client(http2=True, follow_redirects=True, max_redirects=10, cookies=cookiejar, proxy=f'socks5://localhost:{settings.tor_port}')


class TorManager:
    MAX_TRIES = 3
    # Remember the 7-sec wait times, so make cooldown be two of those
    # (otherwise it will retry forever if 429s never end)
    COOLDOWN_TIME = 14
    def __init__(self):
        self.old_tor_connection_pool = None
        self.tor_connection_pool = urllib3.contrib.socks.SOCKSProxyManager(
            'socks5h://127.0.0.1:' + str(settings.tor_port) + '/',
            cert_reqs = 'CERT_REQUIRED',
            maxsize = MAX_CONNECTIONS_PER_HOST)
        self.tor_pool_refresh_time = time.monotonic()
        settings.add_setting_changed_hook(
            'tor_port',
            lambda old_val, new_val: self.refresh_tor_connection_pool(),
        )

        self.new_identity_lock = gevent.lock.BoundedSemaphore(1)
        self.last_new_identity_time = time.monotonic() - 20
        self.try_num = 1

    def refresh_tor_connection_pool(self):
        self.tor_connection_pool.clear()

        # Keep a reference for 5 min to avoid it getting garbage collected
        # while sockets still in use
        self.old_tor_connection_pool = self.tor_connection_pool

        self.tor_connection_pool = urllib3.contrib.socks.SOCKSProxyManager(
            'socks5h://127.0.0.1:' + str(settings.tor_port) + '/',
            cert_reqs = 'CERT_REQUIRED',
            maxsize = MAX_CONNECTIONS_PER_HOST)
        self.tor_pool_refresh_time = time.monotonic()

    def get_tor_connection_pool(self):
        # Tor changes circuits after 10 minutes:
        # https://tor.stackexchange.com/questions/262/for-how-long-does-a-circuit-stay-alive
        current_time = time.monotonic()

        # close pool after 5 minutes
        if current_time - self.tor_pool_refresh_time > 300:
            self.refresh_tor_connection_pool()

        return self.tor_connection_pool

    def new_identity(self, time_failed_request_started):
        '''return error, or None if no error and the identity is fresh'''

        # The overall pattern at maximum (always returning 429) will be
        # R N (0) R N (6) R N (6) R | (12) R N (0) R N (6) ...
        # where R is a request, N is a new identity, (x) is a wait time of
        # x sec, and | is where we give up and display an error to the user.

        print('new_identity: new_identity called')
        # blocks if another greenlet currently has the lock
        self.new_identity_lock.acquire()
        print('new_identity: New identity lock acquired')

        try:
            # This was caused by a request that failed within a previous,
            # stale identity
            if time_failed_request_started <= self.last_new_identity_time:
                print('new_identity: Cancelling; request was from stale identity')
                return None

            delta = time.monotonic() - self.last_new_identity_time
            if delta < self.COOLDOWN_TIME and self.try_num == 1:
                err = ('Retried with new circuit %d times (max) within last '
                       '%d seconds.' % (self.MAX_TRIES, self.COOLDOWN_TIME))
                print('new_identity:', err)
                return err
            elif delta >= self.COOLDOWN_TIME:
                self.try_num = 1

            try:
                port = settings.tor_control_port
                with stem.control.Controller.from_port(port=port) as controller:
                    controller.authenticate('')
                    print('new_identity: Getting new identity')
                    controller.signal(stem.Signal.NEWNYM)
                    print('new_identity: NEWNYM signal sent')
                    self.last_new_identity_time = time.monotonic()
                self.refresh_tor_connection_pool()
            except stem.SocketError:
                traceback.print_exc()
                return 'Failed to connect to Tor control port.'
            finally:
                original_try_num = self.try_num
                self.try_num += 1
                if self.try_num > self.MAX_TRIES:
                    self.try_num = 1

            # If we do the request right after second new identity it won't
            # be a new IP, based on experiments.
            # Not necessary after first new identity
            if original_try_num > 1:
                print('Sleeping for 7 seconds before retrying request')
                time.sleep(7)   # experimentally determined minimum

            return None
        finally:
            self.new_identity_lock.release()

tor_manager = TorManager()


def get_pool(use_tor):
    if not use_tor:
        return pool_manager.get_connection_pool()
    return tor_manager.get_tor_connection_pool()


class HTTPAsymmetricCookieProcessor(urllib.request.BaseHandler):
    '''Separate cookiejars for receiving and sending'''
    def __init__(self, cookiejar_send=None, cookiejar_receive=None):
        import http.cookiejar
        self.cookiejar_send = cookiejar_send
        self.cookiejar_receive = cookiejar_receive

    def http_request(self, request):
        if self.cookiejar_send is not None:
            self.cookiejar_send.add_cookie_header(request)
        return request

    def http_response(self, request, response):
        if self.cookiejar_receive is not None:
            self.cookiejar_receive.extract_cookies(response, request)
        return response

    https_request = http_request
    https_response = http_response

class FetchError(Exception):
    def __init__(self, code, reason='', ip=None, error_message=None):
        if error_message:
            string = code + ' ' + reason + ': ' + error_message
        else:
            string = 'HTTP error during request: ' + code + ' ' + reason
        Exception.__init__(self, string)
        self.code = code
        self.reason = reason
        self.ip = ip
        self.error_message = error_message



def decode_content(content, encoding_header):
    if settings.use_httpx:
        return content
    encodings = encoding_header.replace(' ', '').split(',')
    for encoding in reversed(encodings):
        if encoding == 'identity':
            continue
        if encoding == 'br':
            content = brotli.decompress(content)
        elif encoding == 'gzip':
            content = gzip.decompress(content)
    return content

def save_cookies():
    if not settings.use_httpx:
        pass
    else:
        if not os.path.isdir(settings.data_dir):
            os.makedirs(settings.data_dir)
        try:
            cookiejar.save(filename=cookiejar_file)
        except Exception:
            pass

def load_cookies():
    if not settings.use_httpx:
        pass
    else:
        if not os.path.isdir(settings.data_dir):
            os.makedirs(settings.data_dir)
        try:
            cookiejar.load(filename=cookiejar_file)
            cookiejar.clear_expired_cookies()
        except Exception:
            pass

def fetch_url_response(url, headers=(), timeout=30, data=None,
                       cookiejar_send=None, cookiejar_receive=None,
                       use_tor=True, max_redirects=None):
    '''
    returns response, cleanup_function
    When cookiejar_send is set to a CookieJar object,
     those cookies will be sent in the request (but cookies in response will not be merged into it)
    When cookiejar_receive is set to a CookieJar object,
     cookies received in the response will be merged into the object (nothing will be sent from it)
    When both are set to the same object, cookies will be sent from the object,
     and response cookies will be merged into it.
    '''
    headers = headers if type(headers) is dict else dict(headers)     # Note: Calling dict() on a dict will make a copy
    if have_brotli:
        headers['Accept-Encoding'] = 'gzip, br'
    else:
        headers['Accept-Encoding'] = 'gzip'

    # prevent python version being leaked by urllib if User-Agent isn't provided
    #  (urllib will use ex. Python-urllib/3.6 otherwise)
    if 'User-Agent' not in headers and 'user-agent' not in headers and 'User-agent' not in headers:
        headers['User-Agent'] = 'Python-urllib'

    method = "GET"
    if data is not None:
        method = "POST"
        if isinstance(data, str):
            data = data.encode('utf-8')
        elif not isinstance(data, bytes):
            data = urllib.parse.urlencode(data).encode('utf-8')

    if settings.use_httpx:
        for key, value in headers.items():
            if not isinstance(value, str):
                headers[key] = str(value)
        # Load cookies
        load_cookies()

        if data:
            if isinstance(data, bytes):
                request = httpx_client.build_request(method, url, content=data, headers=headers)
            elif isinstance(data, str):
                request = httpx_client.build_request(method, url, data=data, headers=headers)
        else:
            request = httpx_client.build_request(method, url, headers=headers)
        response = httpx_client.send(request)
        response.status = response.status_code
        response.reason = response.reason_phrase
        # Save response.cookies
        if response.cookies:
            print('Saving updated cookies')
            save_cookies()
        # response.getheader = (lambda name: response.headers.get(name))
        cleanup_func = (lambda r: response.close())
        return response, cleanup_func

    if cookiejar_send is not None or cookiejar_receive is not None:     # Use urllib
        req = urllib.request.Request(url, data=data, headers=headers)

        cookie_processor = HTTPAsymmetricCookieProcessor(cookiejar_send=cookiejar_send, cookiejar_receive=cookiejar_receive)

        if use_tor and settings.route_tor:
            opener = urllib.request.build_opener(sockshandler.SocksiPyHandler(socks.PROXY_TYPE_SOCKS5, "127.0.0.1", settings.tor_port), cookie_processor)
        else:
            if pool_manager.is_proxy_pool():
                if 'socks' in pool_manager.proxy_url['protocol']:
                    if pool_manager.proxy_url['protocol'] == 'socks4':
                        proxy_handler = sockshandler.SocksiPyHandler(socks.PROXY_TYPE_SOCKS4, pool_manager.proxy_url['host'], pool_manager.proxy_url['port'])
                    elif 'socks5' in pool_manager.proxy_url['protocol']:
                        proxy_handler = sockshandler.SocksiPyHandler(socks.PROXY_TYPE_SOCKS5, pool_manager.proxy_url['host'], pool_manager.proxy_url['port'])
                    else: raise NotImplementedError(f"Invalid proxy protocol: {pool_manager.proxy_url['protocol']}")
                else:
                    proxy_handler = urllib.request.ProxyHandler({pool_manager.proxy_url['protocol']: pool_manager.proxy_url['url']})
            else:
                proxy_handler = urllib.request.ProxyHandler()
            opener = urllib.request.build_opener(proxy_handler, cookie_processor)

        response = opener.open(req, timeout=timeout)
        cleanup_func = (lambda r: None)

    else:           # Use a urllib3 pool. Cookies can't be used since urllib3 doesn't have easy support for them.
        # default: Retry.DEFAULT = Retry(3)
        # (in connectionpool.py in urllib3)
        # According to the documentation for urlopen, a redirect counts as a
        # retry. So there are 3 redirects max by default.
        if max_redirects:
            retries = urllib3.Retry(3+max_redirects, redirect=max_redirects, raise_on_redirect=False)
        else:
            retries = urllib3.Retry(3, raise_on_redirect=False)
        pool = get_pool(use_tor and settings.route_tor)
        try:
            response = pool.request(method, url, headers=headers, body=data,
                                    timeout=timeout, preload_content=False,
                                    decode_content=False, retries=retries)
            response.retries = retries
        except urllib3.exceptions.MaxRetryError as e:
            exception_cause = e.__context__.__context__
            if (isinstance(exception_cause, socks.ProxyConnectionError)
                    and settings.route_tor):
                msg = ('Failed to connect to Tor. Check that Tor is open and '
                       'that your internet connection is working.\n\n'
                       + str(e))
                raise FetchError('502', reason='Bad Gateway',
                                 error_message=msg)
            elif isinstance(e.__context__,
                            urllib3.exceptions.NewConnectionError):
                msg = 'Failed to establish a connection.\n\n' + str(e)
                raise FetchError(
                    '502', reason='Bad Gateway',
                     error_message=msg)
            else:
                raise
        cleanup_func = (lambda r: r.release_conn())

    return response, cleanup_func

def fetch_url(url, headers=(), timeout=15, report_text=None, data=None,
              cookiejar_send=None, cookiejar_receive=None, use_tor=True,
              debug_name=None):
    while True:
        start_time = time.monotonic()

        response, cleanup_func = fetch_url_response(
            url, headers, timeout=timeout, data=data,
            cookiejar_send=cookiejar_send, cookiejar_receive=cookiejar_receive,
            use_tor=use_tor)
        response_time = time.monotonic()

        content = response.read()

        read_finish = time.monotonic()

        cleanup_func(response)  # release_connection for urllib3
        if not settings.use_httpx:
            content = decode_content(
                content,
                response.headers.get('Content-Encoding', default='identity'))

        if (settings.debugging_save_responses
                and debug_name is not None
                and content):
            save_dir = os.path.join(settings.data_dir, 'debug')
            if not os.path.exists(save_dir):
                os.makedirs(save_dir)

            with open(os.path.join(save_dir, debug_name), 'wb') as f:
                f.write(content)

        if response.status == 429 or (
            response.status == 302 and (response.headers.get('Location') == url
                or response.headers.get('Location').startswith(
                       'https://www.google.com/sorry/index'
                   )
            )
        ):
            print(response.status, response.reason, response.headers)
            ip = re.search(
                br'IP address: ((?:[\da-f]*:)+[\da-f]+|(?:\d+\.)+\d+)',
                content)
            ip = ip.group(1).decode('ascii') if ip else None
            if not ip:
                ip = re.search(r'IP=((?:\d+\.)+\d+)',
                               response.headers.get('Set-Cookie') or '')
                ip = ip.group(1) if ip else None

            # don't get new identity if we're not using Tor
            if not use_tor:
                raise FetchError('429', reason=response.reason, ip=ip)

            print('Error: Youtube blocked the request because the Tor exit node is overutilized. Exit node IP address: %s' % ip)

            # get new identity
            error = tor_manager.new_identity(start_time)
            if error:
                raise FetchError(
                    '429', reason=response.reason, ip=ip,
                    error_message='Automatic circuit change: ' + error)
            else:
                continue # retry now that we have new identity

        elif response.status >= 400:
            raise FetchError(str(response.status), reason=response.reason,
                             ip=None)
        break

    if report_text:
        print(report_text, '    Latency:', round(response_time - start_time,3), '    Read time:', round(read_finish - response_time,3))



    return content

def head(url, use_tor=False, report_text=None, max_redirects=10):
    pool = get_pool(use_tor and settings.route_tor)
    start_time = time.monotonic()

    # default: Retry.DEFAULT = Retry(3)
    # (in connectionpool.py in urllib3)
    # According to the documentation for urlopen, a redirect counts as a retry
    # So there are 3 redirects max by default. Let's change that
    # to 10 since googlevideo redirects a lot.
    retries = urllib3.Retry(3+max_redirects, redirect=max_redirects,
        raise_on_redirect=False)
    headers = {'User-Agent': 'Python-urllib'}
    response = pool.request('HEAD', url, headers=headers, retries=retries)
    if report_text:
        print(
            report_text,
            '    Latency:',
            round(time.monotonic() - start_time,3))
    return response






class RateLimitedQueue(gevent.queue.Queue):
    ''' Does initial_burst (def. 30) at first, then alternates between waiting waiting_period (def. 5) seconds and doing subsequent_bursts (def. 10) queries. After 5 seconds with nothing left in the queue, resets rate limiting. '''

    def __init__(self, initial_burst=30, waiting_period=5, subsequent_bursts=10):
        self.initial_burst = initial_burst
        self.waiting_period = waiting_period
        self.subsequent_bursts = subsequent_bursts

        self.count_since_last_wait = 0
        self.surpassed_initial = False

        self.lock = gevent.lock.BoundedSemaphore(1)
        self.currently_empty = False
        self.empty_start = 0
        gevent.queue.Queue.__init__(self)


    def get(self):
        self.lock.acquire()     # blocks if another greenlet currently has the lock
        if self.count_since_last_wait >= self.subsequent_bursts and self.surpassed_initial:
            gevent.sleep(self.waiting_period)
            # self.count_since_last_wait = 0
            self.count_since_last_wait -= self.subsequent_bursts

        elif self.count_since_last_wait >= self.initial_burst and not self.surpassed_initial:
            self.surpassed_initial = True
            gevent.sleep(self.waiting_period)
            # self.count_since_last_wait = 0
            self.count_since_last_wait -= self.initial_burst

        self.count_since_last_wait += 1

        if not self.currently_empty and self.empty():
            self.currently_empty = True
            self.empty_start = time.monotonic()

        item = gevent.queue.Queue.get(self)     # blocks when nothing left

        if self.currently_empty:
            if time.monotonic() - self.empty_start >= self.waiting_period:
                self.count_since_last_wait = 0
                self.surpassed_initial = False

            self.currently_empty = False

        self.lock.release()

        return item

    def count_extra(self, amount):
        '''Counts amount more towards the rate limit.'''
        self.count_since_last_wait += amount



class StreamUrlError(Exception): pass

def check_stream_url(client_name, url):
    '''Request first bytes and check if video stream url is valid'''
    client, innertube = get_innertube_client(client_name=client_name)
    try:
        response, cleanup = fetch_url_response(
            url, (('Range', 'bytes=0-0'), ('User-Agent', innertube['INNERTUBE_CONTEXT']['client']['userAgent'])))
    except Exception as e:
        raise StreamUrlError('Couldn\'t reach the video stream: ' + str(e))
    status = response.status
    cleanup(response)
    if status not in (200, 206):
        raise StreamUrlError('YouTube refused the decoded video stream (error %d)' % status)



def download_thumbnail(save_directory, video_id):
    url = "https://i.ytimg.com/vi/" + video_id + "/mqdefault.jpg"
    save_location = os.path.join(save_directory, video_id + ".jpg")
    try:
        thumbnail = fetch_url(url, report_text="Saved thumbnail: " + video_id)
    except urllib.error.HTTPError as e:
        print("Failed to download thumbnail for " + video_id + ": " + str(e))
        return False
    except FetchError as e:
        print("Failed to download thumbnail for " + video_id + ": " + str(e))
        if '404 Not Found' in e.__str__() or "403 Forbidden" in e.__str__():
            thumbnail = b''
    try:
        f = open(save_location, 'wb')
    except FileNotFoundError:
        os.makedirs(save_directory, exist_ok = True)
        f = open(save_location, 'wb')
    f.write(thumbnail)
    f.close()
    return True

def download_thumbnails(save_directory, ids):
    if not isinstance(ids, (list, tuple)):
        ids = list(ids)
    # only do 5 at a time
    # do the n where n is divisible by 5
    i = -1
    for i in range(0, int(len(ids)/5) - 1 ):
        gevent.joinall([gevent.spawn(download_thumbnail, save_directory, ids[j]) for j in range(i*5, i*5 + 5)])
    # do the remainders (< 5)
    gevent.joinall([gevent.spawn(download_thumbnail, save_directory, ids[j]) for j in range(i*5 + 5, len(ids))])






def dict_add(*dicts):
    for dictionary in dicts[1:]:
        dicts[0].update(dictionary)
    return dicts[0]

def video_id(url):
    url_parts = urllib.parse.urlparse(url)
    return urllib.parse.parse_qs(url_parts.query)['v'][0]


# default, sddefault, mqdefault, hqdefault, hq720
def get_thumbnail_url(video_id):
    return settings.img_prefix + "https://i.ytimg.com/vi/" + video_id + "/mqdefault.jpg"

def seconds_to_timestamp(seconds):
    seconds = int(seconds)
    hours, seconds = divmod(seconds,3600)
    minutes, seconds = divmod(seconds,60)
    if hours != 0:
        timestamp = str(hours) + ":"
        timestamp += str(minutes).zfill(2)  # zfill pads with zeros
    else:
        timestamp = str(minutes)

    timestamp += ":" + str(seconds).zfill(2)
    return timestamp



def update_query_string(query_string, items):
    parameters = urllib.parse.parse_qs(query_string)
    parameters.update(items)
    return urllib.parse.urlencode(parameters, doseq=True)


YOUTUBE_DOMAINS = ('youtube.com', 'youtu.be', 'youtube-nocookie.com')
YOUTUBE_URL_RE_STR = r'https?://(?:[a-zA-Z0-9_-]*\.)?(?:'
YOUTUBE_URL_RE_STR += r'|'.join(map(re.escape, YOUTUBE_DOMAINS))
YOUTUBE_URL_RE_STR += r')(?:/[^"]*)?'
YOUTUBE_URL_RE = re.compile(YOUTUBE_URL_RE_STR)


def prefix_url(url):
    if url is None:
        return None
    url = url.lstrip('/')     # some urls have // before them, which has a special meaning
    return '/' + url

def left_remove(string, substring):
    '''removes substring from the start of string, if present'''
    if string.startswith(substring):
        return string[len(substring):]
    return string

def concat_or_none(*strings):
    '''Concatenates strings. Returns None if any of the arguments are None'''
    result = ''
    for string in strings:
        if string is None:
            return None
        result += string
    return result


def prefix_urls(item):
    if settings.proxy_images:
        try:
            item['thumbnail'] = prefix_url(item['thumbnail'])
        except KeyError:
            pass

    try:
        item['author_url'] = prefix_url(item['author_url'])
    except KeyError:
        pass

def add_extra_html_info(item):
    if item['type'] == 'video':
        item['url'] = concat_or_none(URL_ORIGIN, '/watch?v=', item['id'])
        video_info = {}
        for key in ('id', 'title', 'author', 'duration', 'author_id'):
            try:
                video_info[key] = item[key]
            except KeyError:
                video_info[key] = None

        for key in ('approx_view_count', 'time_published'):
            if key in item: video_info[key] = item[key]

        item['video_info'] = json.dumps(video_info)

    elif item['type'] == 'playlist' and item['playlist_type'] == 'radio':
        item['url'] = concat_or_none(
            URL_ORIGIN,
            '/watch?v=', item['first_video_id'],
            '&list=', item['id']
        )
    elif item['type'] == 'playlist':
        item['url'] = concat_or_none(URL_ORIGIN, '/playlist?list=', item['id'])
    elif item['type'] == 'channel':
        item['url'] = concat_or_none(URL_ORIGIN, "/channel/", item['id'])
    else:
        item['url'] = None

    if 'author_url' not in item:
        item['author_url'] = concat_or_none(
            URL_ORIGIN, '/channel/', item.get('author_id')
        )


def check_gevent_exceptions(*tasks):
    for task in tasks:
        if task.exception:
            raise task.exception


# https://stackoverflow.com/a/62888
replacement_map = collections.OrderedDict([
    ('<', '_'),
    ('>', '_'),
    (': ', ' - '),
    (':', '-'),
    ('"', "'"),
    ('/', '_'),
    ('\\', '_'),
    ('|', '-'),
    ('?', ''),
    ('*', '_'),
    ('\t', ' '),
])
DOS_names = {'con', 'prn', 'aux', 'nul', 'com0', 'com1', 'com2', 'com3', 'com4', 'com5', 'com6', 'com7', 'com8', 'com9', 'lpt0', 'lpt1', 'lpt2', 'lpt3', 'lpt4', 'lpt5', 'lpt6', 'lpt7', 'lpt8', 'lpt9'}
def to_valid_filename(name):
    '''Changes the name so it's valid on Windows, Linux, and Mac'''
    # See https://docs.microsoft.com/en-us/windows/win32/fileio/naming-a-file
    # for Windows specs

    # Additional recommendations for Linux:
    # https://dwheeler.com/essays/fixing-unix-linux-filenames.html#standards

    # remove control characters
    name = re.sub(r'[\x00-\x1f]', '_', name)

    # reserved characters
    for reserved_char, replacement in replacement_map.items():
        name = name.replace(reserved_char, replacement)

    # check for all periods/spaces
    if all(c == '.' or c == ' ' for c in name):
        name = '_'*len(name)

    # remove trailing periods and spaces
    name = name.rstrip('. ')

    # check for reserved DOS names, such as nul or nul.txt
    base_ext_parts = name.rsplit('.', maxsplit=1)
    if base_ext_parts[0].lower() in DOS_names:
        base_ext_parts[0] += '_'
    name = '.'.join(base_ext_parts)

    # check for blank name
    if name == '':
        name = '_'

    # check if name begins with a hyphen, period, or space
    if name[0] in ('-', '.', ' '):
        name = '_' + name

    return name


def get_user_agent(ua_platform):
    if ua_platform == 'desktop':
        user_agent = 'Mozilla/5.0 (Windows NT 6.1; rv:91.0) Gecko/20100101 Firefox/91.0'
    elif ua_platform == 'mobile':
        user_agent = 'Mozilla/5.0 (Linux; Android 7.0; Redmi Note 4 Build/NRD90M) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/69.0.3497.100 Mobile Safari/537.36'
    else:
        raise NameError(f'Invalid user agent platform: {ua_platform}')
    return user_agent
mobile_user_agent = get_user_agent('mobile')
desktop_user_agent = get_user_agent('desktop')


# https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/youtube.py#L72
INNERTUBE_CLIENTS = {
    'android': {
        'INNERTUBE_API_KEY': 'AIzaSyA8eiZmM1FaDVjRy-df2KTyQ_vz_yYM39w',
        'INNERTUBE_CONTEXT': {
            'client': {
                'hl': 'en',
                'gl': 'US',
                'clientName': 'ANDROID',
                'clientVersion': '20.05.46',
                'osName': 'Android',
                'osVersion': '12',
                'androidSdkVersion': 31,
                'platform': 'MOBILE',
                'userAgent': 'com.google.android.youtube/20.05.46 (Linux; U; Android 12; US) gzip'
            },
            # https://github.com/yt-dlp/yt-dlp/pull/575#issuecomment-887739287
            #'thirdParty': {
            #    'embedUrl': 'https://google.com',  # Can be any valid URL
            #}
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 3,
        'REQUIRE_JS_PLAYER': False,
    },

    'android-test-suite': {
        'INNERTUBE_API_KEY': 'AIzaSyA8eiZmM1FaDVjRy-df2KTyQ_vz_yYM39w',
        'INNERTUBE_CONTEXT': {
            'client': {
                'hl': 'en',
                'gl': 'US',
                'clientName': 'ANDROID_TESTSUITE',
                'clientVersion': '1.9',
                'osName': 'Android',
                'osVersion': '12',
                'androidSdkVersion': 31,
                'platform': 'MOBILE',
                'userAgent': 'com.google.android.youtube/1.9 (Linux; U; Android 12; US) gzip'
            },
            # https://github.com/yt-dlp/yt-dlp/pull/575#issuecomment-887739287
            #'thirdParty': {
            #    'embedUrl': 'https://google.com',  # Can be any valid URL
            #}
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 3,
        'REQUIRE_JS_PLAYER': False,
    },



    'ios': {
        'INNERTUBE_API_KEY': 'AIzaSyB-63vPrdThhKuerbB2N_l7Kwwcxj6yUAc',
        'INNERTUBE_HOST': 'youtubei.googleapis.com',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'IOS',
                'clientVersion': '19.45.4',
                'deviceMake': 'Apple',
                'deviceModel': 'iPhone16,2',
                'userAgent': 'com.google.ios.youtube/19.45.4 (iPhone16,2; U; CPU iOS 18_1_0 like Mac OS X;)',
                'osName': 'iPhone',
                'osVersion': '18.1.0.22B83',
            }
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 5,
        'REQUIRE_JS_PLAYER': False
    },

    # This client can access age restricted videos (unless the uploader has disabled the 'allow embedding' option)
    # See: https://github.com/zerodytrash/YouTube-Internal-Clients
    'tv_embedded': {
        'INNERTUBE_API_KEY': 'AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8',
        'INNERTUBE_CONTEXT': {
            'client': {
                'hl': 'en',
                'gl': 'US',
                'clientName': 'TVHTML5_SIMPLY_EMBEDDED_PLAYER',
                'clientVersion': '2.0',
                'clientScreen': 'EMBED',
            },
            # https://github.com/yt-dlp/yt-dlp/pull/575#issuecomment-887739287
            'thirdParty': {
                'embedUrl': 'https://www.google.com',  # Can be any valid URL
            }

        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 85,
        'REQUIRE_JS_PLAYER': True,
    },

    'web': {
        'INNERTUBE_API_KEY': 'AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'WEB',
                'clientVersion': '2.20241126.01.00',
                'userAgent': desktop_user_agent,
            }
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 1,
        'REQUIRE_JS_PLAYER': True,
    },

    'web_creator': {
        'INNERTUBE_API_KEY': 'AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'WEB_CREATOR',
                'clientVersion': '1.20241203.01.00',
                'userAgent': desktop_user_agent,
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 62,
        'REQUIRE_JS_PLAYER': True,
    },

    # mweb has 'ultralow' formats
    # See: https://github.com/yt-dlp/yt-dlp/pull/557
    'mweb': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'MWEB',
                'clientVersion': '2.20241202.07.00',
                'userAgent': mobile_user_agent,
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 2,
        'REQUIRE_JS_PLAYER': True,
    },
    'mweb_new': {
        'INNERTUBE_API_KEY': 'AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'MWEB',
                'clientVersion': '2.20260708.05.00',
                # mweb previously did not require PO Token with this UA
                'userAgent': 'Mozilla/5.0 (iPad; CPU OS 16_7_10 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1,gzip(gfe)',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 2,
        'REQUIRE_JS_PLAYER': True,
    },
    'tv': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'TVHTML5',
                'clientVersion': '7.20250126.17.00',
                'userAgent': 'Mozilla/5.0 (PlayStation; PlayStation 4/10.50) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.4 Safari/605.1.15,gzip(gfe)'
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 7,
        'REQUIRE_JS_PLAYER': True,
        'AUTHENTICATED_USER_AGENT': 'Mozilla/5.0 (ChromiumStylePlatform) Cobalt/25.lts.30.1034943-gold (unlike Gecko), Unknown_TV_Unknown_0/Unknown (Unknown, Unknown)',
    },
    'android_vr': {
        'INNERTUBE_API_KEY': 'AIzaSyA8eiZmM1FaDVjRy-df2KTyQ_vz_yYM39w',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'ANDROID_VR',
                'clientVersion': '1.60.19',
                'deviceMake': 'Oculus',
                'deviceModel': 'Quest 3',
                'androidSdkVersion': 32,
                'userAgent': 'com.google.android.apps.youtube.vr.oculus/1.60.19 (Linux; U; Android 12L; eureka-user Build/SQ3A.220605.009.A1) gzip',
                'osName': 'Android',
                'osVersion': '12L',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 28,
        'REQUIRE_JS_PLAYER': False,
    },

    'web': {
        'INNERTUBE_API_KEY': 'AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'WEB',
                'clientVersion': '2.20260121.09.00',
                'userAgent': desktop_user_agent,
            }
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 1,
        'SUPPORTS_COOKIES': True,
        'REQUIRE_JS_PLAYER': True,
    },
    'web_creator': {
        'INNERTUBE_API_KEY': 'AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'WEB_CREATOR',
                'clientVersion': '1.20260708.06.00',
                'userAgent': desktop_user_agent,
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 62,
        'REQUIRE_JS_PLAYER': True,
    },
    # Safari UA returns pre-merged video+audio 144p/240p/360p/720p/1080p HLS formats
    'web_safari': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'WEB',
                'clientVersion': '2.20260708.00.00',
                'userAgent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.5 Safari/605.1.15,gzip(gfe)',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 1,
        'SUPPORTS_COOKIES': True,
        'REQUIRE_JS_PLAYER': True,
    },
    'web_embedded': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'WEB_EMBEDDED_PLAYER',
                'clientVersion': '1.20250310.01.00',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 56,
        'SUPPORTS_COOKIES': True,
        'REQUIRE_JS_PLAYER': True,
    },
    'web_remix': {
        'INNERTUBE_API_KEY': 'AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'WEB_REMIX',
                'clientVersion': '1.20251227.00.00',
                'userAgent': desktop_user_agent,
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 67,
        'REQUIRE_JS_PLAYER': True,
    },
    'web_downgraded': {
        'INNERTUBE_API_KEY': 'AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8',
        'INNERTUBE_CONTEXT': {
            'client': {
                'targetDomain': 'www.youtube.com',
                'clientName': 'WEB', # WEB_PARENT_TOOL
                'clientVersion': '1.20160315', # Available version '1.20160315', '1.20161001', '1.20170222', '1.20260410'
                'userAgent': desktop_user_agent, #"Mozilla/5.0 (X11; OpenBSD amd64; rv:91.0) Gecko/20100101 Firefox/91.0"
            }
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 88,
        'REQUIRE_JS_PLAYER': True,
    },
    # https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/youtube/_base.py
    'tv_simply': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'TVHTML5_SIMPLY',
                'clientVersion': '1.1',
                'userAgent': 'Mozilla/5.0 (PS4; Leanback Shell) Gecko/20100101 Firefox/65.0 LeanbackShell/01.00.01.75 Sony PS4/ (PS4, , no, CH),gzip(gfe)',
                'clientPlatform': 'GAME_CONSOLE',
                'deviceMake': 'Sony',
                'deviceModel': 'PS4',
                'osName': 'PlayStation 4',
                'osVersion': '',
            },
            'thirdParty': {
                'embedUrl': 'https://www.youtube.com',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 75,
        'REQUIRE_JS_PLAYER': True,
    },
    'tv_downgraded': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'TVHTML5',
                # 'clientVersion': '4',
                'clientVersion': '5.20260707',
                # 'userAgent': 'Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version,',
                'userAgent': 'Mozilla/5.0 (PlayStation; PlayStation 4/10.50) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.4 Safari/605.1.15,gzip(gfe)',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 7,
        'SUPPORTS_COOKIES': True,
        'REQUIRE_JS_PLAYER': True,
    },
    'tv_samsung': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'TVHTML5',
                # 'clientVersion': '4',
                'clientVersion': '5.20260707',
                'deviceMake': 'Samsung',
                # 'deviceModel': 'SmartTV',
                'deviceModel': 'UKS9800',
                'userAgent': 'Mozilla/5.0 (SMART-TV; Linux; Tizen 2.4.0) AppleWebKit/538.1 (KHTML, like Gecko) Version/2.4.0 TV Safari/538.1',
                'osName': 'Tizen',
                'osVersion': '2.4.0',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 7,
        'SUPPORTS_COOKIES': True,
        'REQUIRE_JS_PLAYER': True,
    },
    'tv_samsung': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'TVHTML5',
                'clientVersion': '5.20150304',
                'userAgent': 'Mozilla/5.0 (SMART-TV; Linux; Tizen 2.4.0) AppleWebKit/538.1 (KHTML, like Gecko) Version/2.4.0 TV Safari/538.1',
                'clientPlatform': 'TV',
                'deviceMake': 'Samsung',
                'deviceModel': 'SmartTV',
                'osName': 'Tizen',
                'osVersion': '2.4.0',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 7,
        'SUPPORTS_COOKIES': True,
        'REQUIRE_JS_PLAYER': True,
    },
    'tv_sabr': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'TVHTML5',
                'clientVersion': '7.20260707.07.00',
                'userAgent': 'Mozilla/5.0 (PS4; Leanback Shell) Gecko/20100101 Firefox/65.0 LeanbackShell/01.00.01.75 Sony PS4/ (PS4, , no, CH),gzip(gfe)',
                'clientPlatform': 'GAME_CONSOLE',
                'deviceMake': 'Sony',
                'deviceModel': 'PS4',
                'osName': 'PlayStation 4',
                'osVersion': '',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 7,
        'SUPPORTS_COOKIES': True,
        'REQUIRE_JS_PLAYER': True,
    },
    'ipados': {
        'INNERTUBE_API_KEY': 'AIzaSyB-63vPrdThhKuerbB2N_l7Kwwcxj6yUAc',
        'INNERTUBE_HOST': 'youtubei.googleapis.com',
        'INNERTUBE_CONTEXT': {
            'client': {
                'targetDomain': 'm.youtube.com',
                'clientName': 'IOS',
                'clientVersion': '21.03.3',
                'deviceMake': 'Apple',
                'deviceModel': 'iPad7,6',
                'userAgent': 'com.google.ios.youtube/21.03.3 (iPad7,6; U; CPU iPadOS 17_7_10 like Mac OS X; en-US)',
                'osName': 'iPadOS',
                'osVersion': '17.7.10.21H450',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 5,
        'REQUIRE_JS_PLAYER': False
    },
    'ios_producer': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'IOS_PRODUCER',
                'clientVersion': '0.145.123',
                'deviceMake': 'Apple',
                'deviceModel': 'iPhone16,2',
                'userAgent': 'com.google.ios.youtubeproducer/0.145.123 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)',
                'osName': 'iPhone',
                'osVersion': '18.3.2.22D82',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 92,
        'REQUIRE_JS_PLAYER': False,
    },
    'visionos': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'targetDomain': 'youtubei.googleapis.com',
                'clientName': 'VISIONOS',
                'clientVersion': '0.1',
                'deviceMake': 'Apple',
                'deviceModel': 'RealityDevice14,1',
                'osName': 'visionOS',
                'osVersion': '1.3.21O771',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 101,
        'REQUIRE_JS_PLAYER': False,
    },
    'visionos_new': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'VISIONOS',
                'clientVersion': '1.02',
                'deviceMake': 'Apple',
                'deviceModel': 'RealityDevice17,1',
                'userAgent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15',
                'osName': 'visionOS',
                'osVersion': '26.5.23O471',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 101,
        'REQUIRE_JS_PLAYER': False,
    },
    'android_creator': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'ANDROID_CREATOR',
                'clientVersion': '25.03.101',
                'userAgent': 'com.google.android.apps.youtube.creator/25.03.101 (Linux; U; Android 15; en_US; Pixel 9 Pro Fold; Build/AP3A.241005.015.A2; Cronet/132.0.6779.0) gzip',
                'osName': 'Android',
                'osVersion': '15',
                'deviceModel': 'Pixel 9 Pro Fold',
                'deviceMake': 'Google',
                'androidSdkVersion': 35,
                # 'buildId': 'AP3A.241005.015.A2',
                # 'cronetVersion': '132.0.6779.0',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 14,
        'REQUIRE_JS_PLAYER': False,
    },
    # Doesn't require a PoToken for some reason
    'android_sdkless': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'ANDROID',
                'clientVersion': '20.10.38',
                'userAgent': 'com.google.android.youtube/20.10.38 (Linux; U; Android 11) gzip',
                'osName': 'Android',
                'osVersion': '11',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 3,
        'REQUIRE_JS_PLAYER': False,
    },
    'android_xr': {
        'INNERTUBE_API_KEY': 'AIzaSyA8eiZmM1FaDVjRy-df2KTyQ_vz_yYM39w',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'ANDROID_VR',
                'clientVersion': '1.73.21',
                'userAgent': 'com.google.android.apps.youtube.xr/1.73.21 (Linux; U; Android 14; eureka-user Build/UML1.250710.002.A1) gzip',
                'deviceMake': 'Samsung',
                'deviceModel': 'SM-I610',
                'osName': 'Android',
                'osVersion': '14',
                'androidSdkVersion': 34,
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 28,
        'REQUIRE_JS_PLAYER': False,
    },
    'android_vr_pico': {
        'INNERTUBE_API_KEY': 'AIzaSyA8eiZmM1FaDVjRy-df2KTyQ_vz_yYM39w',
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'ANDROID_VR',
                'clientVersion': '1.73.22',
                'deviceMake': 'Pico',
                'deviceModel': 'A8110',
                'androidSdkVersion': 29,
                'userAgent': 'com.google.android.apps.youtube.vr.pico/1.73.22 (Linux; U; Android 10; en_US; A8110 Build/5.13.7) gzip',
                'osName': 'Android',
                'osVersion': '10',
                'osBuild': '5.13.7',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 28,
        'REQUIRE_JS_PLAYER': False,
    },
    'android_producer': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'ANDROID_PRODUCER',
                'clientVersion': '0.111.1',
                'androidSdkVersion': '30',
                'osName': 'Android',
                'osVersion': '11',
                'userAgent': 'com.google.android.apps.youtube.producer/0.111.1 (Linux; U; Android 11) gzip',
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 91,
        'REQUIRE_JS_PLAYER': False,
    },
    'android_kids': {
        'INNERTUBE_CONTEXT': {
            'client': {
                'clientName': 'ANDROID_KIDS',
                'clientVersion': '7.36.1',
                'userAgent': 'com.google.android.apps.youtube.kids/7.36.1 (Linux; U; Android 11) gzip',
                'osName': 'Android',
                'osVersion': '11',
                "androidSdkVersion": 30,
            },
        },
        'INNERTUBE_CONTEXT_CLIENT_NAME': 18,
        'REQUIRE_JS_PLAYER': False,
    },

}


def check_innertube_clients():
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from youtube.yt_data_extract import update_with_new_urls, multi_get

    def check_api(*args):
        time.sleep(2)
        try:
            api_result = call_youtube_api(*args)
        except FetchError as e:
            api_result = json.dumps({
                'playability_status': 'FAILED',
                'playability_error': str(e),
            })
        return args[0], api_result

    api = 'player'
    data = {
        'videoId': get_random_popular_videoId(),
        'contentCheckOk': True,
        'racyCheckOk': True,
    }

    print('Checking InnerTube clients...')
    with ThreadPoolExecutor(max_workers=1) as pool:
        innertube_futures = [pool.submit(check_api, c, api, data) for c in list(INNERTUBE_CLIENTS.keys())]
        innertube_results = [f.result() for f in as_completed(innertube_futures)]

    info_list = []
    for result in innertube_results:
        c_name, player_response = result
        info = {}
        info['player_urls_missing'] = info['age_restricted'] = False
        info['playability_error'] = info['playability_status'] = ''
        update_with_new_urls(info, player_response)
        streaming_data = (json.loads(player_response) or {}).get('streamingData', {})
        yt_formats = streaming_data.get('formats', []) + streaming_data.get('adaptiveFormats', [])
        itags = []
        for fmt in yt_formats:
            if fmt.get('itag') \
            and (fmt.get('url') \
            or dict(urllib.parse.parse_qsl(multi_get(fmt, 'cipher', 'signatureCipher', default=''))).get('url')):
                itags.append(fmt.get('itag'))
        info_list.append({c_name: {
                'playability_status': 'OK' if not info['playability_status'] else info['playability_status'],
                'playability_error': None if not info['playability_error'] else info['playability_error'],
                'available_itags': itags,}})

    return info_list


@cachetools.func.lru_cache(maxsize=20)
def get_innertube_client(client_name=None, is_authenticated=False):
    client_name = client_name or settings.innertube_client_name
    innertube = copy.deepcopy(INNERTUBE_CLIENTS[client_name])
    if innertube.get('AUTHENTICATED_USER_AGENT') and is_authenticated: # alternative user-agent if logged-in
        client_context = innertube.setdefault('INNERTUBE_CONTEXT', {}).setdefault('client', {})
        client_context['userAgent'] = innertube['AUTHENTICATED_USER_AGENT']
    return client_name, innertube

def merge_dicts(*dicts):
    merged = {}
    for a_dict in dicts:
        for k, v in a_dict.items():
            # if ((v is not None and k not in merged) or (isinstance(v, str) and merged[k] == '')):
            if ((v is not None) or (isinstance(v, str) and merged[k] == '')): # if similar key use key-value from last
                merged[k] = v
    return merged
def filter_dict(dct, cndn=lambda _, v: v is not None):
    return {k: v for k, v in dct.items() if cndn(k, v)}

def generate_api_headers(ua_platform='innertube', client_name=None, use_visitor=False, additional_headers=(), update_headers_with=()):
    additional_headers = dict(additional_headers)
    update_headers_with = dict(update_headers_with)

    client, innertube = get_innertube_client(client_name=client_name or settings.innertube_client_name)

    client_headers = None
    client_xhr_headers = {
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.5',
        'Origin': 'https://' + 'www.youtube.com' or innertube.get('INNERTUBE_HOST'),
        'X-Goog-Visitor-Id': get_ytcfg_data(client_name or client)['visitorData'] if use_visitor else None,}

    if ua_platform == 'desktop':
        client_headers = {
            'X-YouTube-Client-Name': '1',
            'X-YouTube-Client-Version': INNERTUBE_CLIENTS['web']['INNERTUBE_CONTEXT']['client']['clientVersion'], # '2.20180830'
            'User-Agent': get_user_agent('desktop'),}
    elif ua_platform == 'mobile':
        client_headers = {
            'X-YouTube-Client-Name': '2',
            'X-YouTube-Client-Version': INNERTUBE_CLIENTS['web']['INNERTUBE_CONTEXT']['client']['clientVersion'], # '2.20180830'
            'User-Agent': get_user_agent('mobile'),}
    elif ua_platform == 'custom_1':
        client_headers = {
            'X-YouTube-Client-Name': innertube['INNERTUBE_CONTEXT_CLIENT_NAME'],
            'X-YouTube-Client-Version': innertube['INNERTUBE_CONTEXT']['client']['clientVersion'],
            'User-Agent': innertube['INNERTUBE_CONTEXT']['client'].get('userAgent') or get_user_agent('mobile'),}
    elif ua_platform == 'innertube':
        client_headers = {
            'X-YouTube-Client-Name': innertube['INNERTUBE_CONTEXT_CLIENT_NAME'],
            'X-YouTube-Client-Version': innertube['INNERTUBE_CONTEXT']['client']['clientVersion'],
            'X-YouTube-Api-Format-Version': '1',
            'User-Agent': innertube['INNERTUBE_CONTEXT']['client'].get('userAgent') or get_user_agent('mobile'),
            'Content-Type': 'application/json',}
    else: raise ValueError(f'Unavailable user agent: {ua_platform}')

    client_xhr_headers = merge_dicts(client_xhr_headers, client_headers, additional_headers)
    client_xhr_headers = {**client_xhr_headers, **update_headers_with}
    return filter_dict(client_xhr_headers)

def generate_cookie_auth_headers(client_name, origin):
    headers = {}
    ytcfg = get_ytcfg_data(client_name)
    _, innertube = get_innertube_client(client_name=client_name)

    headers['Content-Type'] = 'application/json'
    headers['User-Agent'] = innertube['INNERTUBE_CONTEXT']['client']['userAgent']
    headers['X-YouTube-Client-Name'] = str(innertube['INNERTUBE_CONTEXT_CLIENT_NAME'])
    headers['X-YouTube-Client-Version'] = innertube['INNERTUBE_CONTEXT']['client']['clientVersion']
    headers['Origin'] = origin

    if ytcfg.get('visitorData'):
        headers['X-Goog-Visitor-Id'] = ytcfg.get('visitorData', None)

    if ytcfg.get('delegatedSessionId'):
        headers['X-Goog-PageId'] = ytcfg.get('delegatedSessionId')
    if ytcfg.get('delegatedSessionId') or ytcfg.get('sessionIndex') is not None:
        headers['X-Goog-AuthUser'] = ytcfg.get('sessionIndex') if ytcfg.get('sessionIndex') is not None else 0

    import youtube.cookies as cookies_module
    cookies = cookies_module.get_cookies() if cookies_module.is_set_up() else {}
    # special_cookies = []
    # for name, value in cookies.items():
        # if name in ["__Secure-YNID", "__Secure-ROLLOUT_TOKEN", "VISITOR_INFO1_LIVE", "VISITOR_PRIVACY_METADATA", "PREF"]:
            # special_cookies.append(name + '=' + value)
    # headers['Cookie'] = '; '.join(special_cookies) # '; '.join(name + '=' + value for name, value in cookies.items())
    auth = cookies_module.auth_header(cookies, origin=origin, user_session_id=ytcfg.get('userSessionId'))
    if auth is not None:
        if headers.get('X-Goog-AuthUser') == None: headers['X-Goog-AuthUser'] = 0
        headers['Authorization'] = auth
        headers['X-Origin'] = origin

    _, _, _, has_login_info = cookies_module.get_sid_cookies(cookies)
    if ytcfg.get('loggedIn') == True or has_login_info:
        headers['X-Youtube-Bootstrap-Logged-In'] = 'true'

    return headers


player_version_re = re.compile(r'player\\?/([0-9a-fA-F]{8})\\?/')
@cachetools.func.ttl_cache(maxsize=2, ttl=2*3600)
def get_player_version_(headers, video_id):
    player_version = None
    player_version_cache = os.path.join(settings.players_cache_dir, 'player_version.txt')

    if not os.path.exists(settings.players_cache_dir):
        os.makedirs(settings.players_cache_dir)

    # First need to check creation date of file, then remove if old
    if os.path.exists(player_version_cache):
        file_age = time.time() - os.path.getmtime(player_version_cache)
        if file_age > 6*3600:
            print('player_version cache is older than 6 hours')
            os.remove(player_version_cache)

    if not os.path.isfile(player_version_cache):
        iframe_api = 'https://www.youtube.com/iframe_api'
        iframe_dump = 'iframe_dump_'+video_id+'.js'
        if not headers: headers = generate_api_headers()
        iframe_response = fetch_url(iframe_api + '?videoId=' + video_id, headers=headers, report_text='Downloading iframe_api js', debug_name=iframe_dump)
        player_version_search = re.search(player_version_re, iframe_response.decode("utf-8"))

        if player_version_search:
            player_version = player_version_search.group(1)
            with open(player_version_cache, 'w') as file:
                print('Saving extracted player_version from iframe_api')
                file.write(player_version)
        else:
            print('Unable to extract player_version from iframe_api')
            player_version = None
    else:
        with open(player_version_cache, 'r') as file:
            player_version = file.read()

    return player_version

def get_player_version(client, video_id=None, headers=None, info_js=None):
    player_version = None
    player_version_source = ''
    hardcoded_player_version = settings.hardcoded_player_version

    if hardcoded_player_version:
        player_version_source = 'hardcoded'
        player_version = hardcoded_player_version
    elif info_js and not INNERTUBE_CLIENTS[client].get('REQUIRE_JS_PLAYER'):
        player_version_source = 'watch info'
        player_version = re.search(player_version_re, info_js).group(1)
    else:
        player_version_source = 'cache'
        player_version = get_player_version_(headers, video_id)

    if len(player_version) != 8:
        raise Exception(f'Invalid player version format: {player_version }')

    print(f"{player_version_source} player version: {player_version}")

    if info_js and INNERTUBE_CLIENTS[client].get('REQUIRE_JS_PLAYER'):
        player_version_from_info = re.search(player_version_re, info_js).group(1)
        if player_version != player_version_from_info:
            print(f"Warning: different player versions: {player_version} != {player_version_from_info}")

    return player_version

sts_re = re.compile(r'(?:signatureTimestamp|sts)\s*:\s*(?P<sts>[0-9]{5})')
@cachetools.func.lru_cache(maxsize=2)
def get_signature_timestamp(player_version, player_url, player_file, headers):
    signature_timestamp = None
    signature_timestamp_cache = os.path.join(settings.players_cache_dir, 'sts_' + player_version + '.txt')
    if os.path.exists(signature_timestamp_cache):
        with open(signature_timestamp_cache, 'r') as file: signature_timestamp = file.read()
    else:
        base_js = get_player_base_js(player_version, player_url, player_file, headers)

        signature_timestamp_search = sts_re.search(base_js)
        if not signature_timestamp_search == None:
            signature_timestamp = signature_timestamp_search.group(1)

    if signature_timestamp:
        if not os.path.exists(settings.players_cache_dir): os.makedirs(settings.players_cache_dir)
        with open(signature_timestamp_cache, 'w') as file: file.write(signature_timestamp)

    return signature_timestamp



def call_youtube_api(client, api, data, query_params=None, use_visitor=True, report_text='', debug_name=None):
    client_params = INNERTUBE_CLIENTS[client]
    context = client_params['INNERTUBE_CONTEXT']
    key = client_params.get('INNERTUBE_API_KEY') or None
    host = client_params.get('INNERTUBE_HOST') or 'www.youtube.com'

    headers = generate_api_headers(client_name=client, use_visitor=use_visitor)

    video_ids_pot_threshold_update(data.get('videoId'))

    po_token_data = {}
    if use_visitor:
        if settings.use_po_token and data.get('videoId') and settings.pot_bound_type == 2:
            po_token_data = { 'poToken': get_po_token_visitor_data_identifier(identifier=data['videoId'], identifier_type='videoId')['poTokenData'].get('poToken') }
        elif settings.use_po_token:
            po_token_data = { 'poToken': get_po_token_visitor_data(settings.use_po_token)['poTokenData'].get('poToken') }
        context['client']['visitorData'] = get_ytcfg_data(client)['visitorData']

    data['context'] = context
    require_js_player = client_params.get('REQUIRE_JS_PLAYER')
    if require_js_player and data.get('videoId') and use_visitor:
        print('js player is required for this client: ' + str(client))

        player_data = get_player_data(
            client=client,
            video_id=data.get('videoId', ""),
            headers=tuple(headers.items()))
        print(f"Using player version: {player_data['player_version']}")
        signature_timestamp = player_data['signature_timestamp']
        print('Signature timestamp: ' + signature_timestamp)

        if signature_timestamp:
            data['playbackContext'] = {
                    'contentPlaybackContext': {
                      'html5Preference': 'HTML5_PREF_WANTS',
                      'signatureTimestamp': signature_timestamp,
                    }
                }

    if po_token_data and data.get('videoId') and use_visitor:
        data['serviceIntegrityDimensions'] = po_token_data

    url = 'https://' + host + '/youtubei/v1/' + api
    if query_params: url = url + '?' + urllib.parse.urlencode(query_params)
    elif key and not query_params: url = url + '?key=' + key

    data = json.dumps(data)
    response = fetch_url(
        url, data=data, headers=headers,
        debug_name=debug_name if debug_name else 'youtubei_' + api + '_' + client,
        report_text=report_text if report_text else None if report_text is None else 'Fetched ' + client + ' youtubei ' + api
    ).decode('utf-8')
    return response


# def call_youtube_api_old(client, api, data):
    # client_params = INNERTUBE_CLIENTS[client]
    # context = client_params['INNERTUBE_CONTEXT']
    # key = client_params['INNERTUBE_API_KEY']
    # host = client_params.get('INNERTUBE_HOST') or 'www.youtube.com'
    # user_agent = context['client'].get('userAgent') or mobile_user_agent
    # visitor_data = get_ytcfg_data(client)['visitorData']

    # url = 'https://' + host + '/youtubei/v1/' + api + '?key=' + key
    # if visitor_data:
        # context['client'].update({'visitorData': visitor_data})
    # data['context'] = context

    # data = json.dumps(data)
    # headers = (('Content-Type', 'application/json'),('User-Agent', user_agent))
    # if visitor_data:
        # headers = ( *headers, ('X-Goog-Visitor-Id', visitor_data ))
    # response = fetch_url(
        # url, data=data, headers=headers,
        # debug_name='youtubei_' + api + '_' + client,
        # report_text='Fetched ' + client + ' youtubei ' + api
    # ).decode('utf-8')
    # return response



from youtube.yt_data_extract import (normalize_url)
from gevent.lock import Semaphore
gevent_lock = Semaphore()
def get_player_data(client=None, video_id=None, player_version=None, headers=None, info_js=None, include_basejs=False):
    if not client: client, _ = get_innertube_client(client_name=settings.innertube_client_name)
    video_id="60ItHLz5WEA" # Use constant video_id - this is experimental only
    player_data = get_player_data_(client, video_id, player_version, headers, info_js, include_basejs)
    return player_data

@cachetools.func.ttl_cache(maxsize=3, ttl=1*3600)
def get_player_data_(client=None, video_id=None, player_version=None, headers=None, info_js=None, include_basejs=False):

    if not player_version:
        player_version = get_player_version(client, video_id=video_id, headers=headers, info_js=info_js)
    player_url = 'https://www.youtube.com/s/player/' + player_version + '/player_ias.vflset/en_US/base.js'
    player_file = os.path.join(settings.players_cache_dir, 'iframe_api_base_' + player_version + '.js')

    if INNERTUBE_CLIENTS[client].get('REQUIRE_JS_PLAYER') and (include_basejs or not os.path.isfile(player_file)):
        gevent_lock.acquire()
        base_js = get_player_base_js(player_version, player_url, player_file, headers)
        gevent_lock.release()
    else: base_js = None

    signature_timestamp = get_signature_timestamp(player_version, player_url, player_file, headers)

    player_data = {
        'player_version': player_version,
        'player_url': player_url,
        'player_name': player_file,
        'signature_timestamp': signature_timestamp,
        'base_js': base_js,
    }

    return player_data

@cachetools.func.lru_cache(maxsize=1)
def get_player_base_js(player_version, player_url, player_name, headers=None): # info['player_version'] info['base_js'] info['player_name']
    """return content of base.js or None"""

    if not player_name:
        return 'Could not find player name'

    if not headers:
        headers = generate_api_headers()

    base_js = None
    if not os.path.exists(settings.players_cache_dir):
        os.mkdir(settings.players_cache_dir)
    if os.path.exists(player_name):
        try:
            with open(player_name, 'rb') as file:
                base_js = file.read()
                file.close()
        except:
            base_js = None
    else:
        base_js = fetch_url(player_url, headers=headers, report_text='Fetching player url (base.js) version ' + player_version, debug_name=player_name)
        try:
            with open(player_name, 'wb') as file:
                file.write(base_js)
                file.close()
                if os.path.getsize(player_name) < 2000000: base_js = None
        except OSError:
            print('An OS error prevents accessing ' + player_name)

    if base_js == None:
        raise Exception("Unable to access base_js " + player_name)
    else:
        base_js = base_js.decode('utf-8')

    return base_js


visitor_data_re = re.compile(r'''"visitorData":\s*?"(.+?)"''')
visitor_data_re1 = re.compile(r'''"VISITOR_DATA":"([^"]+)"''')
ytcfg_re = re.compile(r'ytcfg\.set\s*\(\s*({.+?})\s*\)\s*;')
def get_data_from_ytcfg_endpoint_(client_name, videoId=None, visitorData=None):
    ytcfg = {}
    headers = {}
    yt_data = {
        'visitorData': None,
        'dataSyncId': None,
        'userSessionId': None,
        'delegatedSessionId': None,
        'sessionIndex': None,
        'loggedIn': None,
        'playerVersion': None,
        'playabilityStatus': None,
        'INNERTUBE': {
            'INNERTUBE_API_KEY': None,
            'INNERTUBE_CONTEXT': {'client': {}},
            'INNERTUBE_CONTEXT_CLIENT_NAME': None,
        },
        'poTokenData': {},
    }
    yt_endpoint = {
        'mweb': 'https://m.youtube.com',
        'web': 'https://www.youtube.com',
        'web_safari': 'https://www.youtube.com',
        'web_music': 'https://music.youtube.com',
        'web_creator': 'https://studio.youtube.com',
        # 'web_embedded': f'https://www.youtube.com/embed/{video_id}?html5=1',
        'tv': 'https://www.youtube.com/tv',
        'tv_downgraded': 'https://www.youtube.com/tv',
        'tv_samsung': 'https://www.youtube.com/tv',
        # 'tv_simply': 'https://www.youtube.com/tv',
    }
    if client_name not in yt_endpoint: client_name = 'mweb'
    originalUrl = yt_endpoint[client_name]

    if videoId and visitorData:
        headers = generate_api_headers(update_headers_with=(
            ('User-Agent', INNERTUBE_CLIENTS[client_name]['INNERTUBE_CONTEXT']['client'].get('userAgent') or get_user_agent('mobile')),
            ('Referer', INNERTUBE_CLIENTS[client_name]['INNERTUBE_CONTEXT'].get('thirdParty', {}).get('embedUrl') or 'https://www.youtube.com'),
            ('X-Goog-Visitor-Id', visitorData),))
        response = fetch_url(
            f'https://m.youtube.com/watch?bpctr=9999999999&has_verified=1&hl=hl&gl=gl&v={videoId}',
            headers=headers).decode('utf-8')
    else:
        headers['User-Agent'] = INNERTUBE_CLIENTS[client_name]['INNERTUBE_CONTEXT']['client'].get('userAgent', '').replace(',gzip(gfe)', '') or get_user_agent('mobile')
        headers['Referer'] = INNERTUBE_CLIENTS[client_name]['INNERTUBE_CONTEXT'].get('thirdParty', {}).get('embedUrl') or 'https://www.youtube.com'
        response = fetch_url(originalUrl, headers=headers, report_text=f'Fetching {client_name} endpoint').decode()

    ytcfg_match = re.search(ytcfg_re, response)
    if ytcfg_match:
        ytcfg = json.loads(ytcfg_match.group(1))
    else:
        print('Unable to find ytcfg')
        visitor_data_match = re.search(visitor_data_re, response) or re.search(visitor_data_re1, response)
        if visitor_data_match: yt_data['visitorData'] = visitor_data_match.group(1)
        else: print('Unable to find visitorData')

    from youtube.yt_data_extract import multi_deep_get

    yt_data['visitorData'] = multi_deep_get(ytcfg,
        ['INNERTUBE_CONTEXT', 'client', 'visitorData'],
        ['responseContext', 'visitorData'],
        ['VISITOR_DATA'], default=None)
    yt_data['playerVersion'] = multi_deep_get(ytcfg,
    ['PLAYER_JS_URL'],
    ['WEB_PLAYER_CONTEXT_CONFIGS', 'WEB_PLAYER_CONTEXT_CONFIG_ID_LIVING_ROOM_WATCH', 'jsUrl'], # tv
    ['WEB_PLAYER_CONTEXT_CONFIGS', 'WEB_PLAYER_CONTEXT_CONFIG_ID_LIVING_ROOM_WATCH', 'trustedJsUrl', 'privateDoNotAccessOrElseTrustedResourceUrlWrappedValue'],
    ['WEB_PLAYER_CONTEXT_CONFIGS', 'WEB_PLAYER_CONTEXT_CONFIG_ID_KEVLAR_WATCH', 'jsUrl'], # web
    ['WEB_PLAYER_CONTEXT_CONFIGS', 'WEB_PLAYER_CONTEXT_CONFIG_ID_KEVLAR_WATCH', 'trustedJsUrl', 'privateDoNotAccessOrElseTrustedResourceUrlWrappedValue'],
    ['WEB_PLAYER_CONTEXT_CONFIGS', 'WEB_PLAYER_CONTEXT_CONFIG_ID_MWEB_WATCH', 'jsUrl'], # mweb
    ['WEB_PLAYER_CONTEXT_CONFIGS', 'WEB_PLAYER_CONTEXT_CONFIG_ID_MWEB_WATCH', 'trustedJsUrl', 'privateDoNotAccessOrElseTrustedResourceUrlWrappedValue'],
    default='///').split('/')[3]
    if yt_data['playerVersion'] in [None, ''] or len(yt_data['playerVersion']) != 8:
        try: yt_data['playerVersion'] = re.search(player_version_re, json.dumps(ytcfg)).group(1)
        except: yt_data['playerVersion'] = None

    yt_data['INNERTUBE']['INNERTUBE_API_KEY'] = multi_deep_get(ytcfg, ['INNERTUBE_API_KEY'], default=None)
    ytcfg_context = multi_deep_get(ytcfg, ['INNERTUBE_CONTEXT'], default=None)
    client_context_keys = [
        'deviceMake', 'deviceModel', 'userAgent', 'clientPlatform', 'clientName', 'clientVersion',
        'osName', 'osVersion', 'androidSdkVersion', 'platform', 'clientScreen', 'targetDomain',]
    if ytcfg_context and 'client' in ytcfg_context:
        for k in client_context_keys:
            if k in ytcfg_context['client']: yt_data['INNERTUBE']['INNERTUBE_CONTEXT']['client'][k] = ytcfg_context['client'][k]
    yt_data['INNERTUBE']['INNERTUBE_CONTEXT_CLIENT_NAME'] = multi_deep_get(ytcfg, ['INNERTUBE_CONTEXT_CLIENT_NAME'], default=None)

    def parse_data_sync_id(datasyncId):
        if not datasyncId: return None, None
        first, _, second = datasyncId.partition('||')
        if second: return first, second
        return None, first

    yt_data['dataSyncId'] = multi_deep_get(ytcfg, ['DATASYNC_ID'], ['responseContext', 'mainAppWebResponseContext', 'datasyncId'], default=None)
    yt_data['userSessionId'] = multi_deep_get(ytcfg, ['USER_SESSION_ID'], default=None) or parse_data_sync_id(yt_data['dataSyncId'])[1]
    yt_data['delegatedSessionId'] = multi_deep_get(ytcfg, ['DELEGATED_SESSION_ID'], default=None) or parse_data_sync_id(yt_data['dataSyncId'])[0]
    yt_data['sessionIndex'] = multi_deep_get(ytcfg, ['SESSION_INDEX'], default=None)
    yt_data['loggedIn'] = multi_deep_get(ytcfg, ['LOGGED_IN'], default=False)

    if yt_data['visitorData']:
        yt_data['playabilityStatus'] = get_data_from_api_or_check('android', get_random_popular_videoId(), yt_data['visitorData'])['playabilityStatus']

    return yt_data

def get_data_from_api_or_check(client_name, videoId=None, visitorData=None):
    yt_data = {
        'visitorData': None,
        'dataSyncId': None,
        'userSessionId': None,
        'delegatedSessionId': None,
        'sessionIndex': None,
        'loggedIn': None,
        'playerVersion': None,
        'playabilityStatus': None,
        'INNERTUBE': {
            'INNERTUBE_API_KEY': None,
            'INNERTUBE_CONTEXT': {'client': {}},
            'INNERTUBE_CONTEXT_CLIENT_NAME': None,
        },
        'poTokenData': {},
    }
    client = INNERTUBE_CLIENTS[client_name]['INNERTUBE_CONTEXT']['client']
    if videoId and visitorData:
        origin = 'https://www.youtube.com'
        api = 'player'
        data = {
            'videoId': videoId,
            'contentCheckOk': True,
            'racyCheckOk': True,
            "request": {"internalExperimentFlags": [], "useSsl": True,},
            "user": {"lockedSafetyMode": False,},}
    else:
        origin = 'https://youtubei.googleapis.com'
        api = 'visitor_id'
        data = {
            "request": {"internalExperimentFlags": [], "useSsl": True,},
            "user": {"lockedSafetyMode": False,},}
    payload = {
        'context': {
            'client': {
                'hl': 'en',
                'gl': 'US',
                'clientName': client['clientName'],
                'clientVersion': client['clientVersion'],
                'userAgent': client.get('userAgent') or get_user_agent('mobile'),
                'osName': client.get('osName', ''),
                'osVersion': client.get('osVersion', ''),
                "utcOffsetMinutes": 0,
            },
        },
        **data,
    }
    headers = {
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.5',
        'Content-Type': 'application/json',
        'X-Goog-Visitor-Id': visitorData,
        'X-YouTube-Client-Name': str(INNERTUBE_CLIENTS[client_name]['INNERTUBE_CONTEXT_CLIENT_NAME']),
        'X-YouTube-Client-Version': client['clientVersion'],
        'X-YouTube-Api-Format-Version': '1' if visitorData else '2',
        'User-Agent': client.get('userAgent') or get_user_agent('mobile'),
        'Origin': origin,
    }
    if not visitorData: del headers['X-Goog-Visitor-Id']

    response = fetch_url(
        origin + f'/youtubei/v1/{api}?prettyPrint=false',
        data=json.dumps(payload), headers=headers,
        debug_name='youtubei_' + api + '_' + client_name,
        report_text='Fetched ' + client_name + ' youtubei ' + api
    )
    response = json.loads(response.decode('utf-8'))
    from youtube.yt_data_extract import multi_deep_get
    if videoId and visitorData:
        yt_data['playabilityStatus'] = multi_deep_get(response, ['playabilityStatus', 'status'], default=None)
        # formats = multi_deep_get(response, ['streamingData', 'formats'], default=[])
        # for format in formats:
            # if format['itag'] == 18: yt_data['playabilityStatus'] = 'OK'
    else:
        yt_data['visitorData'] = multi_deep_get(response, ['responseContext', 'visitorData'], default=None)
    return yt_data

def is_valid_visitor_using_watch(client_name, videoId, visitorData):
    headers = generate_api_headers(update_headers_with=(('User-Agent', INNERTUBE_CLIENTS[client_name]['INNERTUBE_CONTEXT']['client']['userAgent']), ('X-Goog-Visitor-Id', visitorData),))
    watch_html = fetch_url(
        f'https://m.youtube.com/watch?bpctr=9999999999&has_verified=1&hl=hl&gl=gl&v={videoId}',
        headers=headers
    ).decode('utf-8')
    from youtube.yt_data_extract import extract_watch_info_from_html, signature_solver
    junk_info = extract_watch_info_from_html(watch_html)
    signature_solver(settings.signature_solver_id, junk_info)
    format_url = junk_info['formats'][1]['url'] or junk_info['formats'][0]['url']
    if format_url == None: return False # sabr forced and no itag 18
    try: check_stream_url(client_name, format_url)
    except StreamUrlError: return False
    except Exception: raise
    return True

@cachetools.func.ttl_cache(maxsize=3, ttl=2*3600)
def get_data_from_ytcfg_endpoint(client_name):
    videoId = get_random_popular_videoId()
    retries = 1
    while retries > 0:
        # yt_data = get_data_from_api_or_check(client_name)
        yt_data = get_data_from_ytcfg_endpoint_(client_name)
        # if yt_data['visitorData']:
            # tv type clients and mweb client fail this check
            # if get_data_from_api_or_check(client_name, videoId, yt_data['visitorData'])['playabilityStatus'] == 'OK': break
            # else: print('Invalid visitorData. Trying to generate new visitorData!')
        # else: break
        retries -= 1
        # time.sleep(2)
    return yt_data

@cachetools.func.ttl_cache(maxsize=3, ttl=12*3600)
def generate_ytcfg_data(client_name, visitor_type):
    # There are different options to get visitorData
    if visitor_type == 'po_token':   yt_data = get_po_token_visitor_data(settings.use_po_token)
    elif visitor_type == 'api':      yt_data = get_data_from_api_or_check(client_name)
    elif visitor_type == 'ytcfg':    yt_data = get_data_from_ytcfg_endpoint(client_name)
    else: raise NotImplementedError('Unknown visitor_type')
    yt_data = {'type': visitor_type, 'timestamp': str(datetime.now()), **yt_data}
    return yt_data

def read_ytcfg_data(yt_data_cache, visitor_type):
    if visitor_type: print(f'Getting {visitor_type} type yt_data from cache')
    with open(yt_data_cache, 'r') as file:
        yt_data = json.load(file)
    return yt_data

@cachetools.func.ttl_cache(maxsize=3, ttl=2*3600)
def get_ytcfg_data_(client_name, visitor_type):
    yt_data = {}
    yt_data_cache = os.path.join(settings.players_cache_dir, 'yt_data.txt')

    if not os.path.exists(settings.players_cache_dir):
        os.makedirs(settings.players_cache_dir)

    if os.path.exists(yt_data_cache):
        file_age = time.time() - os.path.getmtime(yt_data_cache)
        if file_age > 12*3600:
            print('yt_data cache is older than 12 hours')
            os.remove(yt_data_cache)
        else:
            yt_data = read_ytcfg_data(yt_data_cache, visitor_type=None)
            if yt_data.get('type') != visitor_type:
                os.remove(yt_data_cache)

    if not os.path.isfile(yt_data_cache):
        yt_data = generate_ytcfg_data(client_name, visitor_type)
        if yt_data.get('visitorData'):
            print(f"Got new {visitor_type} type yt_data: {len(yt_data.get('visitorData'))}")
            with open(yt_data_cache, 'w') as file:
                file.write(json.dumps(yt_data))
        else:
            print('Unable to generate yt_data')

    yt_data = read_ytcfg_data(yt_data_cache, visitor_type)
    return yt_data

def get_ytcfg_data(client_name=None):
    if not client_name: client_name, _ = get_innertube_client(client_name=settings.innertube_client_name)
    if settings.use_po_token: visitor_type = 'po_token'
    else: visitor_type = 'ytcfg'
    yt_data = get_ytcfg_data_(client_name, visitor_type)
    return yt_data

def reset_visitor_data_po_token(reset_type='full'):
    def reset_visitor():
        get_data_from_ytcfg_endpoint.cache_clear()
        get_ytcfg_data_.cache_clear()
        generate_ytcfg_data.cache_clear()
        visitor_data_cache = os.path.join(settings.players_cache_dir, 'yt_data.txt')
        if os.path.exists(visitor_data_cache): os.remove(visitor_data_cache)
    def reset_po_token():
        generate_po_token.cache_clear()
        get_po_token_visitor_data.cache_clear()

    if reset_type == 'full':
        print('Resetting po_token and ytcfg data')
        reset_visitor()
        reset_po_token()
    elif reset_type == 'visitor':
        print('Resetting ytcfg data')
        reset_visitor()
    elif reset_type == 'po_token':
        print('Resetting po_token data')
        reset_po_token()
    else: raise NotImplementedError(reset_type)

po_token_reset = False
video_ids_pot_threshold = []
def video_ids_pot_threshold_update(identifier):
    '''Reset if po_token cache if video_id count is more/equal than settings.pot_videos_threshold'''
    if settings.use_po_token and settings.pot_videos_threshold > 0 and identifier:
        global video_ids_pot_threshold
        global po_token_reset
        if identifier not in video_ids_pot_threshold:
            if len(video_ids_pot_threshold) >= settings.pot_videos_threshold:
                video_ids_pot_threshold = []
                reset_visitor_data_po_token('po_token')
                po_token_reset = True
            video_ids_pot_threshold.append(identifier)


@cachetools.func.ttl_cache(maxsize=1, ttl=2*3600)
def get_po_token_visitor_data(c_p, identifier=''):
    yt_data = {'poTokenData': {}}
    global po_token_reset
    if settings.use_po_token:
        gevent_lock.acquire()
        yt_data_cache = os.path.join(settings.players_cache_dir, 'yt_data.txt')
        if os.path.exists(yt_data_cache):
            yt_data = read_ytcfg_data(yt_data_cache, visitor_type=None)
        if yt_data.get('type') != 'po_token':
            reset_visitor_data_po_token()
            print(f"Generating session bound po_token...")
            yt_data = generate_po_token(settings.po_token_provider, identifier)
            po_token_reset = False
        elif po_token_reset and settings.pot_bound_type == 1:
            print(f"Regenerate session bound po_token...")
            yt_data = generate_po_token(settings.po_token_provider, identifier, visitor_type='po_token')
            po_token_reset = False
        if yt_data.get('poTokenData', {}) == {}:
            if identifier: print('Unable to get player bound po_token')
            else: print('Unable to get po_token')
        gevent_lock.release()
    return yt_data

pt_vd_identifiers_cache = cachetools.TTLCache(256, 2*3600)
def get_po_token_visitor_data_identifier(identifier, identifier_type='videoId'):
    yt_empty_data = {'poTokenData': {}}
    global po_token_reset
    if settings.use_po_token:
        if len(identifier) == 0: return yt_empty_data
        if settings.pot_bound_type == 2 and settings.pot_videos_threshold > 0 and not po_token_reset:
            used_ids = list(pt_vd_identifiers_cache.keys())
            if used_ids:
                last_used_yt_data = dict(pt_vd_identifiers_cache.get((used_ids[-1])))
                last_used_yt_data['poTokenData']['identifier'] = identifier
                pt_vd_identifiers_cache[(identifier)] = last_used_yt_data
        po_token_reset = False
        yt_data = pt_vd_identifiers_cache.get((identifier))
        if yt_data: return yt_data
        print(f"Generating player bound po_token for '{identifier_type}: {identifier}' ...")
        yt_data = generate_po_token(settings.po_token_provider, identifier, visitor_type='po_token')
        if yt_data.get('poTokenData', {}) == {} or not yt_data.get('poTokenData', {}).get('poToken'):
            print('Unable to get player bound po_token')
            return yt_empty_data
        pt_vd_identifiers_cache[(identifier)] = yt_data
    return yt_data

@cachetools.func.ttl_cache(maxsize=256, ttl=2*3600)
def generate_po_token(po_token_provider, identifier='', visitor_type='ytcfg'):
    # print('Generating po_token...')

    js_dir = os.path.join(settings.other_dir, 'js')
    js_extra_dir = os.path.join(js_dir, 'pot')
    if not os.path.isdir(js_dir): os.makedirs(js_dir)

    yt_data = get_ytcfg_data_(settings.innertube_client_name, visitor_type)
    yt_data['type'] = 'po_token'
    yt_data['poTokenData'] = {}

    if po_token_provider < 4:

        if po_token_provider == 1:
            pot_generator_script = 'generate_po_token.js'
            response_type = 'po_token'
        elif po_token_provider == 2:
            pot_generator_script = 'generate_po_token_2.js'
            response_type = 'po_token_2'
        elif po_token_provider == 3:
            pot_generator_script = 'botGuard/vm/botGuard1.js'
            response_type = 'po_token_3'

        pot_generator_fullpath = os.path.join(js_extra_dir, pot_generator_script)
        if not os.path.isfile(pot_generator_fullpath):
            print("pot_generator_script unavailable")
            return yt_data

        curdir = os.getcwd()
        os.chdir(js_extra_dir)

        print('po_token generation starts. Please wait until it finishes... (30 seconds)')
        from youtube.yt_data_extract import _run_js_runtime_file
        if identifier == '': output = _run_js_runtime_file(pot_generator_fullpath, response_type=response_type)
        else: output = _run_js_runtime_file(pot_generator_fullpath, identifier, response_type=response_type)

        if po_token_provider == 3: # botGuard do not retrieve visitorData so use ytcfg visitorData
            output['visitorData'] = yt_data['visitorData']

        os.chdir(curdir)

    elif po_token_provider == 4:
        import urllib.request
        proxy = ''
        if settings.route_tor > 0:
            proxy = f'socks5h://localhost:{settings.tor_port}'
        if settings.proxy_url.strip() and settings.use_proxy != 0:
            proxy = settings.proxy_url.strip()
        client, client_params = get_innertube_client(client_name='web') # other clients not working
        context = client_params['INNERTUBE_CONTEXT']
        payload = {'bypass_cache': True, 'innertube_context': context}
        visitorData = yt_data['visitorData']
        if not identifier: payload['content_binding'] = visitorData
        else: payload['content_binding'] = identifier
        if proxy: payload['proxy'] = proxy
        try:
            if proxy:
                # workaround for fetch_url which doesn't work with localhost if proxy is enabled.
                with urllib.request.urlopen('http://localhost:4416/ping') as resp:
                    ping_result = json.loads(resp.read())
            else:
                ping_result = json.loads(fetch_url('http://localhost:4416/ping').decode())
            print(f"Using bgutil server {ping_result['version']}")
            if not proxy:
                response = fetch_url('http://localhost:4416/get_pot',
                    report_text=f'Getting po_token via bgutil server',
                    headers={'Content-Type': 'application/json'},
                    data=json.dumps(payload))
            else:
                print(f'Getting po_token via bgutil server')
                req = urllib.request.Request(url='http://localhost:4416/get_pot',
                    headers={'Content-Type': 'application/json'},
                    data=json.dumps(payload).encode('utf-8'))
                with urllib.request.urlopen(req) as resp:
                    response = resp.read()
            output = json.loads(response.decode())
            output['visitorData'] = visitorData
        except Exception as err:
            print(err)
            print('''Unable to generate po_token.
                Make sure that bgutil server is running on localhost:4416.
                Refer to https://github.com/Brainicism/bgutil-ytdlp-pot-provider for more detils.''')
            return yt_data

    if identifier:
        output['identifier'] = identifier
    print(f"Got player_pot: { len(output['poToken']) }")
    yt_data['poTokenData'] = output

    return yt_data


def append_po_token(info, identifier=''):
    po_token = None
    if identifier:
        yt_data = pt_vd_identifiers_cache.get((identifier))
        if yt_data: po_token = yt_data['poTokenData'].get('poToken')
    if not po_token:
        po_token = get_po_token_visitor_data(settings.use_po_token)['poTokenData'].get('poToken')
    if po_token:
        info['poToken'] = po_token
        tmp = []
        for fmt in info['formats']:
            if fmt['url']:
                fmt['url'] += f'&pot={po_token}'
                tmp.append(fmt)
        info['formats'] = tmp
    else:
        return False


def get_random_popular_videoId():
    import random
    popular_videos = [
        '60ItHLz5WEA', 'uelHwf8o7_U', 'pXRviuL6vMY', 'k85mRPqvMbE', 'hT_nvWreIhg', '9bZkp7q19f0',
        'JGwWNGJdvx8', 'djV11Xbc914', '1G4isv_Fylg', '8sgycukafqQ', 'ScNNfyq3d_w', 'WNeLUngb-Xg',
    ]
    videoId = random.choice(popular_videos)
    return videoId

