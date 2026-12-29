"""Regressions: independence follows the models that answered; a probe is never stranded."""
import io
import json
from unittest import mock

import pytest

from probatum.kernel import llm
from probatum.kernel.llm import HttpModel, ModelError, ModelRouter
from probatum.kernel.provider_health import ProviderHealthRegistry
from tests.fakes import Evaluator, Producer
from tests.test_run import Base


class Flaky:
    """One healthy model that returns a 503 for a single call type."""
    def __init__(self, identity, real, fail_on):
        self.identity, self.real, self.fail_on = identity, real, fail_on

    def ask(self, system, user, schema):
        if schema.__name__ == self.fail_on:
            raise ModelError("HTTP 503", retryable=True, status_code=503)
        return self.real.ask(system, user, schema)


class Backup:
    identity = "backup.example/m"

    def __init__(self):
        self.producer, self.evaluator = Producer(), Evaluator()

    def ask(self, system, user, schema):
        judge = schema.__name__ in ("Support", "Review", "PairAssessments")
        return (self.evaluator if judge else self.producer).ask(system, user, schema)


class SharedFallback(Base):
    def run_with(self, writer_fails, judge_fails):
        backup = Backup()
        self.start(ModelRouter(Flaky("producer.example/m", Producer(), writer_fails), backup),
                   ModelRouter(Flaky("evaluator.example/m", Evaluator(), judge_fails), backup))
        self.task = self.run_it()
        return self.task["A"]["assurance_record"]

    def test_backup_that_wrote_and_judged_is_not_independent(self):
        record = self.run_with("Report", "Support")
        self.assertEqual(record["evaluation"]["independence_level"], "SAME_MODEL")
        self.assertIn("backup.example/m", record["evaluation"]["producer"])
        self.assertNotEqual(self.task["outcome"], "VERIFIED_COMPLETE")

    def test_backup_used_only_for_writing_stays_independent(self):
        record = self.run_with("Report", None)
        self.assertEqual(record["evaluation"]["independence_level"], "SEPARATE_PROVIDER")


@pytest.mark.parametrize("probe", ["null_content", "unexpected_error"])
def test_probe_is_released_however_it_ends(probe):
    health, clock = ProviderHealthRegistry(threshold=1, cooldown_seconds=1), [100.0]

    def reply(content):
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    model = HttpModel("http://127.0.0.1:1/v1", "k", "m", attempts=1, sleep=lambda _: None)
    with mock.patch.object(llm, "provider_health", health), \
            mock.patch("time.monotonic", lambda: clock[0]), \
            mock.patch.object(llm, "open_no_redirect") as urlopen:
        urlopen.side_effect = OSError("down")
        with pytest.raises(ModelError):
            model._post({})
        clock[0] += 2
        urlopen.side_effect = [reply(None) if probe == "null_content" else ValueError("bad header")]
        with pytest.raises((ModelError, ValueError)):
            model._post({})
        clock[0] += 2
        urlopen.side_effect = [reply("ok")]
        assert model._post({}) == "ok"
