"""Standalone htdemucs benchmark. See benchmark_htdemucs.md for setup."""
import argparse
import json
import os
import platform
import time
from collections import Counter
from importlib.metadata import version
from unittest.mock import patch

import torch
from demucs.apply import apply_model
from demucs.pretrained import get_model


def report(**fields):
    print(json.dumps(fields), flush=True)


def probe(model, mix, device):
    events = Counter()

    def trace_conv(module, inputs, output):
        events[f'conv2d:{inputs[0].device}->{output.device}'] += 1

    def trace_fft(fn):
        def wrapped(x, *args, **kwargs):
            events[f'{fn.__name__}:{x.device}'] += 1
            return fn(x, *args, **kwargs)
        return wrapped

    conv = next(m for m in model.modules() if isinstance(m, torch.nn.Conv2d))
    hook = conv.register_forward_hook(trace_conv)
    try:
        with patch.object(torch, 'stft', trace_fft(torch.stft)), patch.object(
                torch, 'istft', trace_fft(torch.istft)):
            return separate(model, mix, device)
    finally:
        hook.remove()
        report(device=device, probe=events)


def separate(model, mix, device):
    if device == 'mps':
        torch.mps.synchronize()
    start = time.perf_counter()
    stems = apply_model(model, mix, device=device, shifts=0, overlap=0.25, split=True)
    if device == 'mps':
        torch.mps.synchronize()
    return stems.cpu(), time.perf_counter() - start


@torch.no_grad()
def benchmark(seconds, probe_only):
    # Independent stereo white noise, no audio files.
    origin = torch.randn(1, 2, 44100 * seconds, generator=torch.Generator().manual_seed(42)) * 0.05
    ref = origin.mean(dim=1, keepdim=True)
    mean, std = ref.mean(), ref.std()
    mix = (origin - mean) / (std + 1e-8)
    model = get_model('htdemucs').eval()
    baseline = None
    for device in ('cpu', 'mps'):
        if device == 'mps' and not torch.backends.mps.is_available():
            report(device=device, skipped='MPS unavailable')
            return
        model.to(device)
        params = {p.device.type for p in model.parameters()}
        report(seconds=seconds, device=device, parameters=sorted(params), sources=model.sources)
        if params != {device}:
            raise RuntimeError('Unexpected parameter device')
        run = probe if probe_only else separate
        stems, elapsed = run(model, mix, device)
        if stems.shape != (1, 4, 2, origin.size(-1)) or not stems.isfinite().all():
            raise ValueError('Invalid stem shape or non-finite output')
        stems.mul_(std).add_(mean)
        vocals = stems[:, model.sources.index('vocals')]
        rms = [s.square().mean().sqrt().item() for s in stems.unbind(1)]
        rms.append((origin - vocals).clamp(-1, 1).square().mean().sqrt().item())
        if not all(v > 0 for v in rms):
            raise ValueError('Silent output')
        report(device=device, elapsed=elapsed, realtime=seconds / elapsed,
               shape=list(stems.shape), stem_and_backing_rms=rms)
        if baseline is None:
            baseline, cpu_time = stems, elapsed
        else:
            report(speedup=cpu_time / elapsed, rmse=[(a-b).square().mean().sqrt().item()
                   for a, b in zip(baseline.unbind(1), stems.unbind(1))])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=240, help='0 runs the 2s probe only')
    args = parser.parse_args()
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    report(macOS=platform.mac_ver()[0], arch=platform.machine(), python=platform.python_version(),
           torch=torch.__version__, demucs=version('demucs'), threads=torch.get_num_threads(),
           mps_built=torch.backends.mps.is_built(), available=torch.backends.mps.is_available(),
           fallback=os.getenv('PYTORCH_ENABLE_MPS_FALLBACK', 'unset'))
    benchmark(2, True)
    if args.seconds:
        benchmark(args.seconds, False)
