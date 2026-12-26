"""Measure cold provider admission without changing task or provider state."""
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

from karma_adapter import KarmaAdapter
from monitoring import ResourceWait, resource_state
from runtime_memory import HEADROOM, capacity_observation, recheck_mac_capacity


def admission(cold_memory_bytes, storage, *, native_fit=False):
    if not (native_fit and cold_memory_bytes is None) and (
            type(cold_memory_bytes) is not int or not 0 < cold_memory_bytes <= 2**53 - 1):
        raise ValueError('Cold memory estimate must be a positive safe integer in bytes')
    storage = Path(storage)
    if not storage.is_absolute():
        raise ValueError('Startup measurement storage must be an absolute path')
    at = time.time()
    hardware = resource_state(storage, refresh=True, newer_than=at)
    if hardware.get('admitted') and hardware['sample']['wall_time'] < at:
        hardware = {
            'available': False, 'admitted': False, 'decision': None,
            'reason': 'No fresh hardware observation for provider startup',
        }
    result = {
        'admitted': False,
        'decision': hardware.get('decision'),
        'reason': hardware['reason'],
        'at': at,
        'cold_memory_bytes': cold_memory_bytes,
        'system_reserve_bytes': HEADROOM,
        'hardware': hardware,
        'native_fit_only': native_fit and cold_memory_bytes is None,
        'peak_memory_verified': False,
    }
    if not hardware.get('available'):
        return result
    sample = hardware['sample']
    available = (sample['available_bytes'] if sample.get('profile') == 'portable-memory-v1'
                 else sample['free_bytes'] + sample['inactive_bytes'])
    # An explicit first native load has no measured footprint. This check
    # admits only the current machine reserve. Strata sizes its own runtime;
    # the manager refreshes pressure while waiting for generation readiness.
    increment = cold_memory_bytes or 0
    allocation = KarmaAdapter().memory_allocation(increment, available, HEADROOM)
    result.update(available_bytes=available, memory_allocation=allocation)
    if not hardware['admitted']:
        return result
    try:
        second = recheck_mac_capacity(storage, hardware, allocation['decision'])
    except ResourceWait as error:
        result.update(hardware=error.state, decision=error.state.get('decision'), reason=str(error))
        result['capacity_recheck'] = {'first': capacity_observation(hardware, allocation, increment),
                                      'second': {'hardware': error.state}}
        result.pop('available_bytes')
        result.pop('memory_allocation')
        return result
    if second is not None:
        first = capacity_observation(hardware, allocation, increment)
        sample = second['sample']
        available = sample['free_bytes'] + sample['inactive_bytes']
        allocation = KarmaAdapter().memory_allocation(increment, available, HEADROOM)
        result.update(hardware=second, available_bytes=available, memory_allocation=allocation,
                      capacity_recheck={'first': first, 'second': capacity_observation(second, allocation, increment)})
    result.update(admitted=allocation['decision'] == 'ALLOW', decision=allocation['decision'])
    result['reason'] = ('Measured hardware and cold provider memory allocation allow startup'
                        if result['admitted'] else
                        'Cold provider memory estimate and system reserve exceed available memory')
    if cold_memory_bytes is None:
        result['reason'] = ('Current hardware and system reserve allow a monitored native first load; '
                            'the model peak footprint is unknown' if result['admitted'] else
                            'Current hardware or system reserve blocks a native first load')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--cold-memory-bytes', type=int)
    mode.add_argument('--native-fit', action='store_true')
    mode.add_argument('--hold-slot', action='store_true')
    parser.add_argument('--storage', type=Path)
    parser.add_argument('--runtime-directory', type=Path)
    args = parser.parse_args(argv)
    if args.hold_slot:
        return hold_slot(args.runtime_directory)
    try:
        if args.storage is None:
            with TemporaryDirectory(prefix='sutra-provider-startup-') as directory:
                result = admission(args.cold_memory_bytes, Path(directory), native_fit=args.native_fit)
        else:
            result = admission(args.cold_memory_bytes, args.storage, native_fit=args.native_fit)
    except ValueError as error:
        print(json.dumps({'admitted': False, 'decision': None, 'reason': str(error),
                          'at': time.time()}, allow_nan=False))
        return 2
    print(json.dumps(result, allow_nan=False))
    return 0


def hold_slot(directory):
    """Let a trusted JS operation hold the same OS lease as model inference."""
    from monitoring import ResourceWait
    from runtime_memory import lease
    if directory is None or not directory.is_absolute():
        print(json.dumps({'held': False, 'reason': 'The native runtime directory must be absolute'}), flush=True)
        return 2
    previous = os.environ.get('SUTRA_RUNTIME_DIR')
    os.environ['SUTRA_RUNTIME_DIR'] = str(directory)
    try:
        with lease():
            print(json.dumps({'held': True}), flush=True)
            sys.stdin.buffer.read(1)
    except (ResourceWait, OSError) as error:
        print(json.dumps({'held': False, 'reason': str(error)[:600]}), flush=True)
        return 2
    finally:
        if previous is None:
            os.environ.pop('SUTRA_RUNTIME_DIR', None)
        else:
            os.environ['SUTRA_RUNTIME_DIR'] = previous
    return 0


if __name__ == '__main__':
    sys.exit(main())
