"""Unit tests for SlackDaemon._classify_interrupt (soft vs hard interrupt)."""

import asyncio

from slack_daemon import SlackDaemon

c = SlackDaemon._classify_interrupt


class TestClassifyInterrupt:
    def test_bang_prefix_is_hard_with_remainder(self):
        assert c("! 改成只回答人民币") == ("hard", "改成只回答人民币")

    def test_bang_alone_is_hard_stop(self):
        assert c("!") == ("hard", "")

    def test_english_stopword_alone(self):
        assert c("stop") == ("hard", "")
        assert c("STOP") == ("hard", "")

    def test_chinese_stopword_alone(self):
        assert c("停") == ("hard", "")
        assert c("中断") == ("hard", "")

    def test_chinese_stop_prefix_keeps_instruction(self):
        assert c("停 只回答人民币报价") == ("hard", "只回答人民币报价")

    def test_english_stop_prefix_keeps_instruction(self):
        kind, rem = c("stop do it differently")
        assert kind == "hard" and rem == "do it differently"

    def test_normal_message_is_soft(self):
        msg = "问中文价格时只需要回答人民币报价，不要把海外的价格也吐出来"
        assert c(msg) == ("soft", msg)

    def test_soft_trims_whitespace(self):
        assert c("   keep going please   ") == ("soft", "keep going please")

    def test_bang_midword_not_triggered(self):
        # only a *leading* '!' is an interrupt; '!' elsewhere is normal text
        assert c("run tests!") == ("soft", "run tests!")


def _busy_daemon():
    d = SlackDaemon.__new__(SlackDaemon)  # skip AsyncApp construction
    d._queued = {}
    d._run_tasks = {}
    d.posts = []

    async def _post(channel, thread_ts, text):
        d.posts.append(text)

    d._post = _post
    return d


class TestHandleBusy:
    """Regression: _handle_busy used user_id without receiving it (NameError), so
    every message sent mid-run was dropped with no acknowledgement."""

    def test_soft_queue_keeps_author(self):
        d = _busy_daemon()
        asyncio.run(d._handle_busy("C1", "1.0", "also do y", "UALICE"))
        assert d._queued == {"1.0": [("UALICE", "also do y")]}
        assert len(d.posts) == 1

    def test_hard_interrupt_queues_remainder_with_author(self):
        d = _busy_daemon()
        asyncio.run(d._handle_busy("C1", "1.0", "stop do it differently", "UBOB"))
        assert d._queued == {"1.0": [("UBOB", "do it differently")]}
