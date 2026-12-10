"""
With dynamic_timeout, a request that times out is sent again with twice the
timeout, up to max_timeout, and the raised timeout is kept for the requests
that follow. Without it a timeout stays what it was: a 408, at once.
"""
import json
import os
import tempfile
import threading
from unittest.mock import Mock, patch

import requests

from grobid_client.grobid_client import GrobidClient


def _client(**kwargs):
    with patch('grobid_client.grobid_client.GrobidClient._test_server_connection'):
        with patch('grobid_client.grobid_client.GrobidClient._configure_logging'):
            client = GrobidClient(check_server=False, **kwargs)
    client.logger = Mock()
    client.config['sleep_time'] = 0
    return client


def _post(answers):
    """A post() that plays `answers` in turn, the last one for ever.

    An answer is a status, or 'timeout' for a request that times out.
    Returns the function and the list of the timeouts it was called with.
    """
    timeouts = []
    handles = []

    def post(url, files=None, data=None, headers=None, timeout=None):
        timeouts.append(timeout)
        if files:
            handles.append(files['input'][1])
        answer = answers[min(len(timeouts), len(answers)) - 1]
        if answer == 'timeout':
            raise requests.exceptions.ReadTimeout('slow')
        return (Mock(text='<TEI>ok</TEI>' if answer == 200 else 'busy'), answer)

    post.handles = handles
    return post, timeouts


def _process(client, answers):
    post, timeouts = _post(answers)
    with patch.object(GrobidClient, 'post', side_effect=post):
        _, status, text = client.process_pdf('processFulltextDocument', b'%PDF-bytes')
    return status, text, timeouts, post.handles


class TestOffByDefault:

    def test_a_timeout_is_a_408_at_once(self):
        client = _client()
        status, text, timeouts, _ = _process(client, ['timeout', 200])
        assert status == 408 and 'timeout' in text.lower()
        assert timeouts == [180]
        assert client.config['timeout'] == 180

    def test_the_defaults(self):
        client = _client()
        assert client.config['dynamic_timeout'] is False
        assert client.config['max_timeout'] == 720


class TestRetry:

    def test_the_document_is_sent_again_with_twice_the_timeout(self):
        client = _client(dynamic_timeout=True)
        status, text, timeouts, handles = _process(client, ['timeout', 200])
        assert (status, text) == (200, '<TEI>ok</TEI>')
        assert timeouts == [180, 360]
        assert len({id(h) for h in handles}) == 2        # a new stream per attempt
        assert all(h.closed for h in handles)            # none left open
        client.logger.warning.assert_called_once()
        assert '360' in client.logger.warning.call_args[0][0]

    def test_the_raised_timeout_is_kept_for_the_next_documents(self):
        client = _client(dynamic_timeout=True)
        _process(client, ['timeout', 200])
        assert client.config['timeout'] == 360
        status, _, timeouts, _ = _process(client, [200])
        assert status == 200
        assert timeouts == [360]

    def test_it_stops_at_the_maximum_with_a_408(self):
        client = _client(dynamic_timeout=True)
        status, text, timeouts, _ = _process(client, ['timeout'])
        assert status == 408 and 'timeout' in text.lower()
        assert timeouts == [180, 360, 720]
        assert client.config['timeout'] == 720
        client.logger.error.assert_called_once()

    def test_the_maximum_is_reached_when_it_is_not_a_doubling(self):
        client = _client(dynamic_timeout=True, timeout=200, max_timeout=600)
        _, _, timeouts, _ = _process(client, ['timeout'])
        assert timeouts == [200, 400, 600]

    def test_a_timeout_at_the_maximum_is_not_retried(self):
        client = _client(dynamic_timeout=True, timeout=720)
        status, _, timeouts, _ = _process(client, ['timeout', 200])
        assert status == 408
        assert timeouts == [720]

    def test_a_timeout_above_the_maximum_is_not_lowered(self):
        client = _client(dynamic_timeout=True, timeout=900)
        status, _, timeouts, _ = _process(client, ['timeout', 200])
        assert status == 408
        assert timeouts == [900]
        assert client.config['timeout'] == 900

    def test_a_timeout_while_the_server_is_busy_is_retried_too(self):
        client = _client(dynamic_timeout=True)
        with patch.object(client._stopping, 'wait', return_value=False):
            status, _, timeouts, _ = _process(client, [503, 'timeout', 503, 200])
        assert status == 200
        assert timeouts == [180, 180, 360, 360]

    def test_an_interrupted_run_does_not_retry(self):
        client = _client(dynamic_timeout=True)
        client._stopping.set()
        status, _, timeouts, _ = _process(client, ['timeout', 200])
        assert status == 408
        assert timeouts == [180]
        assert client.config['timeout'] == 180

    def test_other_request_errors_are_not_retried(self):
        client = _client(dynamic_timeout=True)

        def post(url, files=None, data=None, headers=None, timeout=None):
            raise requests.exceptions.ConnectTimeout('unreachable')

        with patch.object(GrobidClient, 'post', side_effect=post) as posted:
            _, status, _ = client.process_pdf('processFulltextDocument', b'%PDF-bytes')
        assert status == 500
        assert posted.call_count == 1
        assert client.config['timeout'] == 180

    def test_a_citation_list_is_sent_again_as_well(self):
        client = _client(dynamic_timeout=True)
        post, timeouts = _post(['timeout', 200])
        with tempfile.TemporaryDirectory() as d:
            txt = os.path.join(d, 'refs.txt')
            with open(txt, 'w', encoding='utf-8') as fh:
                fh.write('A reference.\n')
            with patch.object(GrobidClient, 'post', side_effect=post):
                _, status, text = client.process_txt(
                    'processCitationList', txt, False, False, False, False, False, False, False)
        assert (status, text) == (200, '<TEI>ok</TEI>')
        assert timeouts == [180, 360]


class TestRaisedOnceByWorkersTogether:

    def test_two_timeouts_on_the_same_value_raise_it_once(self):
        client = _client(dynamic_timeout=True)
        assert client._raise_timeout('a.pdf', 180) is True
        assert client._raise_timeout('b.pdf', 180) is True     # retried, with a's raise
        assert client.config['timeout'] == 360
        assert client.logger.warning.call_count == 1

    def test_a_pool_timing_out_together_doubles_once(self):
        client = _client(dynamic_timeout=True)
        gate = threading.Barrier(8)
        lock = threading.Lock()
        timeouts = []

        def post(url, files=None, data=None, headers=None, timeout=None):
            with lock:
                timeouts.append(timeout)
            if timeout == 180:
                gate.wait(timeout=10)                          # all 8 are in flight
                raise requests.exceptions.ReadTimeout('slow')
            return (Mock(text='<TEI>ok</TEI>'), 200)

        with patch.object(GrobidClient, 'post', side_effect=post):
            results = client.process_documents(
                'processFulltextDocument', [b'%PDF-' + bytes([65 + i]) for i in range(8)], n=8)
        assert [status for _, status, _ in results] == [200] * 8
        assert sorted(timeouts) == [180] * 8 + [360] * 8
        assert client.config['timeout'] == 360


class TestConfiguration:

    def _config_file(self, directory, **values):
        path = os.path.join(directory, 'config.json')
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump(values, fh)
        return path

    def test_the_config_file_turns_it_on(self):
        with tempfile.TemporaryDirectory() as d:
            client = _client(config_path=self._config_file(
                d, timeout=10, dynamic_timeout=True, max_timeout=30))
        _, _, timeouts, _ = _process(client, ['timeout'])
        assert timeouts == [10, 20, 30]

    def test_the_constructor_overrides_the_config_file(self):
        with tempfile.TemporaryDirectory() as d:
            client = _client(config_path=self._config_file(
                d, dynamic_timeout=True, max_timeout=30), dynamic_timeout=False, max_timeout=400)
        assert client.config['dynamic_timeout'] is False
        assert client.config['max_timeout'] == 400

    def test_the_shipped_config_leaves_it_off(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        client = _client(config_path=os.path.join(root, 'config.json'))
        assert client.config['dynamic_timeout'] is False
        assert client.config['max_timeout'] == 720
