"""Python-only proxy for the documented workloads; never invokes real Docker."""
import importlib.util
import os
import platform
import sqlite3
import subprocess
import sys
from pathlib import Path

from run import Benchmark, ROOT, command, summarize, write_json

spec = importlib.util.spec_from_file_location('integration_fixture', ROOT / 'tests/integration/run.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def main(output):
    output.mkdir(mode=0o700)
    cli = [sys.executable, '-B', '-m', 'release_gate']
    fixture.CONTROLLERS['python'] = cli
    harness = Benchmark.__new__(Benchmark)
    harness.controllers = {'python': cli}
    harness.env = {'PATH': os.environ['PATH'], 'PYTHONPATH': str(ROOT / 'python/src')}
    harness.raw = output / 'trials.jsonl'
    harness.results = []
    write_json(output / 'environment.json', dict(kernel=platform.release(), arch=platform.machine(),
               python=sys.version, sqlite=sqlite3.sqlite_version, curl=command(['curl', '--version']).splitlines()[0],
               openssh=subprocess.run(['ssh', '-V'], capture_output=True, check=True, text=True).stderr.strip(),
               docker='simulated', rust='not measured', read_samples_per_scenario=50, warm_samples=30,
               cold_rollout='unmeasured'))

    def setup(case):
        case.implementation = 'python'
        case.setUp()
        case.publish_v2()
        v1 = case.make(1, case.v1)
        case.gate('apply', *v1, reason='runtime_verified')
        return v1, case.make(2)

    def sample(case, scenario, index, argv, code, reason):
        harness.bundle = case.prefix[1]
        before = case.identity()
        row = harness.invoke('python', case.prefix[-1], *argv)
        receipt = row['receipt']
        stable = case.identity() == before if code == 2 else None
        match = None
        if scenario == 'warm_rollout':
            container, image, mutations = case.identity()
            match = (container == receipt.get('container_id') and image == fixture.IMAGE2
                     and mutations == before[2] + 1 and receipt.get('manifest_digest') == case.v2
                     and receipt.get('observed_image_id') == image and receipt.get('health') == 'passed')
        row.update(scenario=scenario, pair=index, implementation='python', runtime_unchanged=stable,
                   docker_match=match, correct=row['exit_code'] == code and receipt.get('reason') == reason
                   and stable is not False and match is not False)
        if index:
            harness.save(row)
        if not row['correct']:
            raise RuntimeError(f'{scenario} sample {index}: exit={row["exit_code"]}, reason={receipt.get("reason")}')

    try:
        case = fixture.GateContract()
        try:
            v1, v2 = setup(case)
            altered = case.files / 'altered.json'
            altered.write_bytes(v2[0].read_bytes() + b'\n')
            for scenario, argv, code, reason in (
                ('status', ('status',), 0, 'status_ok'), ('validate', ('validate', *v2), 0, 'approval_valid'),
                ('invalid', ('apply', altered, v2[1]), 2, 'bad_signature'),
                ('replay', ('apply', *v1), 2, 'replayed_request'),
            ):
                for _ in range(3):
                    sample(case, scenario, 0, argv, code, reason)
                for index in range(1, 51):
                    sample(case, scenario, index, argv, code, reason)
        finally:
            case.doCleanups()
        for index in range(1, 31):
            case = fixture.GateContract()
            try:
                _, v2 = setup(case)
                sample(case, 'warm_rollout', index, ('apply', *v2), 0, 'runtime_verified')
            finally:
                case.doCleanups()
    finally:
        write_json(output / 'summary.json', summarize(harness.results))
        print(f'{len(harness.results)} measured trials; {sum(row["correct"] for row in harness.results)} correct')


if __name__ == '__main__':
    main(Path(sys.argv[1]))
