# Nana 上的 htdemucs 分离基准

## 实测结果

240 秒同一素材，预热后各测一次。MPS 混合执行比 4 线程 CPU 快 3.64 倍，节省 30.88 秒。两者均在 60 秒以内，MPS 低于 30 秒。结果仅代表本机此次分离计算，未测线上整条处理流程或并发负载。

| 路径 | 耗时 | 实时倍速 | 人声 RMS | 伴奏 RMS |
| --- | ---: | ---: | ---: | ---: |
| CPU 4 线程 | 42.586 秒 | 5.64× | 0.00182190 | 0.04975219 |
| MPS + CPU | 11.711 秒 | 20.49× | 0.00182191 | 0.04975219 |

两端输出均为 `[1, 4, 2, 10584000]`，全部有限且各轨有能量。鼓、贝斯、其他、人声的两端 RMSE 依次为 `4.51e-8`、`3.96e-9`、`4.05e-8`、`9.45e-9`。

首次独立 2 秒探针 CPU 用时 0.849 秒，MPS 用时 2.352 秒。正式运行的 2 秒探针分别为 0.809 和 0.368 秒。短样本受首次执行开销影响较大，不宜直接外推。

## 复现

从项目根目录运行。实测环境为 macOS 27.2.1 arm64、Python 3.12.12。首次运行会下载官方模型权重 `955717e8-8726e21a.th` 到临时目录，SHA-256 为 `8726e21a993978c7ba086d3872e7608d7d5bfca646ca4aca459ffda844faa8b4`。无需访问曲库或启动服务。

```sh
D=$(mktemp -d /tmp/ktv-mps.XXXXXX)
uv venv --python 3.12 "$D/venv"
uv pip install --python "$D/venv/bin/python" demucs==4.0.1 torch==2.16.0 torchaudio==2.11.1 numpy==2.6.0
TORCH_HOME="$D/cache" PYTORCH_ENABLE_MPS_FALLBACK=0 "$D/venv/bin/python" tests/benchmark_htdemucs.py --seconds 0
TORCH_HOME="$D/cache" PYTORCH_ENABLE_MPS_FALLBACK=0 "$D/venv/bin/python" tests/benchmark_htdemucs.py
```

默认先在同一进程内用 2 秒探针预热两端，再测 240 秒。`--seconds 0` 只跑探针。MPS 不可用时输出跳过原因，算子报错会中止。逐行输出 JSON，`elapsed` 单位为秒，`realtime` 为素材秒数除以耗时，`speedup` 为 CPU 耗时除以 MPS 耗时。

## 方法与边界

- 固定种子 42 生成 44.1 kHz 双声道 float32 白噪声。同一份归一化张量先跑 CPU 再跑 MPS。两者均设 PyTorch 算子内 4 线程、算子间 1 线程。
- 沿用 `ktv-tools/app/demucs_sep.py` 的归一化、`shifts=0`、`overlap=0.25` 和混音减人声的伴奏算法。使用 PyPI Demucs 4.0.1 的 `apply_model`，省略线上进度回调。计时包含分段推理、分段传输和 CPU 合并，MPS 在计时前后同步。下载、加载、模型迁移、归一化、输出检查和音频编解码均不计入。
- 探针记录首个 Conv2d 的输入输出以及 `torch.stft`、`torch.istft` 的实际输入设备。关闭 PyTorch 通用自动回退后，MPS 模型参数及卷积仍在 MPS，两个频谱操作均在 CPU。Demucs 的 `spec.py` 和 `htdemucs.py` 显式把相关计算移到 CPU，`apply.py` 将整轨保留在输入设备 CPU。探针仅覆盖这些操作，无法据此推算 GPU 利用率。
- 检查四轨形状、有限值及各轨和限幅伴奏的非零 RMS，计算两端反归一化后的逐轨 RMSE。合成噪声只能检验计算路径和数值一致性，无法评估歌曲分离听感。
