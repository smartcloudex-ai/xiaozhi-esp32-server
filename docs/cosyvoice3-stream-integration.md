# CosyVoice3 本地流式 TTS 接入指南

本文说明如何让 `xiaozhi-server` 通过 `cosyvoice_stream` 适配器接入自部署的 CosyVoice3 流式 TTS 服务。

`cosyvoice_stream` 适配器位于 `main/xiaozhi-server/core/providers/tts/cosyvoice_stream.py`，`config.yaml` 中已内置 `CosyVoice3StreamTTS` 配置模板。

## 1. 架构说明

```
小智设备 <--Opus--> xiaozhi-server (cosyvoice_stream 适配器)
                         │  POST /tts  {"text": "...", "format": "pcm"}
                         │  Authorization: Bearer <API Key>（可选）
                         ▼
             自部署 CosyVoice3 FastAPI TTS 服务
                         │  HTTP chunked 流式返回
                         ▼
             audio/pcm：pcm_s16le / 24000Hz / 单声道 / 无容器头
```

适配器逐块接收 PCM，按 60ms 帧编码为 Opus 推送到音频队列（`InterfaceType.SINGLE_STREAM`），设备端边生成边播放，不需要等整句合成完成。

## 2. CosyVoice3 服务端接口约定

如果使用本仓库提供的 CosyVoice3 独立 TTS 服务，请确认其接口满足以下约定（自建服务只要满足同样约定即可接入）：

| 项目 | 约定 |
|---|---|
| 接口 | `POST /tts` |
| 请求体 | `application/json`，`{"text": "要合成的文本", "format": "pcm"}` |
| 鉴权（可选） | 请求头 `Authorization: Bearer <API Key>` 或 `X-API-Key: <API Key>` |
| 成功响应 | `200 OK`，`Content-Type: audio/pcm`，`Transfer-Encoding: chunked` |
| 音频格式 | `pcm_s16le`，24000Hz，单声道，16-bit 小端，无 WAV 头 |
| 服务繁忙 | 立即返回 `429`，响应体 `{"detail":{"code":"TTS_BUSY","message":"TTS service is busy. Please retry later."}}`，`Retry-After: 1` |
| 推理失败（首块前） | `500`，响应体 `{"detail":{"code":"TTS_INFERENCE_ERROR","message":"..."}}` |

> 注意：适配器固定按 24000Hz 单声道 16-bit PCM 解码，服务端输出采样率/声道数必须一致，否则会出现变调或变速。

## 3. 配置方式（推荐）

`config.yaml` 中的 `CosyVoice3StreamTTS` 只是默认模板（`url` 为 `127.0.0.1`、API Key 为占位符）。实际部署建议在 `main/xiaozhi-server/data/.config.yaml` 中覆盖，`.config.yaml` 会与 `config.yaml` 深度合并，只需写差异项：

```yaml
selected_module:
  TTS: CosyVoice3StreamTTS

TTS:
  CosyVoice3StreamTTS:
    type: cosyvoice_stream
    url: "http://<CosyVoice3服务IP>:8000/tts"
    headers:
      Authorization: "Bearer <你的 API Key>"
    params:
      format: "pcm"
    output_dir: tmp/
    tts_timeout: 120
```

如果服务端未开启鉴权，删除 `headers` 即可。

### 配置项说明

| 配置项 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `type` | 是 | - | 固定为 `cosyvoice_stream`，对应 `core/providers/tts/cosyvoice_stream.py` |
| `url` | 否 | `http://127.0.0.1:8000/tts` | CosyVoice3 服务端 `/tts` 接口地址（兼容 `api_url` 字段） |
| `headers` | 否 | `{}` | 请求头字典，如 `Authorization: "Bearer <API Key>"` |
| `params` | 否 | `{format: "pcm"}` | 附加到请求体的参数；`text` 由适配器按句填入，`format` 默认 `pcm` |
| `output_dir` | 否 | `tmp/` | 临时音频目录（与其它 TTS 适配器一致） |
| `tts_timeout` | 否 | `15`（秒） | 单句请求总超时，局域网自部署服务建议 `120` |
| `language` | 否 | `中文` | 语种标记，与其它 TTS 适配器保持一致 |

### 修改说明

1. `selected_module.TTS` 改为 `CosyVoice3StreamTTS`（不修改 `config.yaml` 中的默认 `EdgeTTS`）；
2. `url` 填写 CosyVoice3 服务实际地址，确保 `xiaozhi-server` 所在机器可以访问；
3. `headers` 中的 API Key 与服务端 `auth.api_key` 一致；
4. 重启 `xiaozhi-server` 生效。

## 4. 验证

1. 启动 `xiaozhi-server`，日志中 TTS 类型为 `cosyvoice_stream`；
2. 与设备对话，语音应在首句生成完之前就开始播放（边生成边播放）；
3. 查看 CosyVoice3 服务端请求日志（如 `requests.jsonl`），确认每个请求记录了 `first_audio_chunk`、`rtf`、`http_status` 等字段；
4. 若服务端返回 429，说明已达到服务端并发上限，适配器会记录 `CosyVoice3 TTS请求失败: 429` 并结束该句音频，可提高服务端并发能力或减少同时在线设备数。

## 5. 常见问题

- **启动报 `不支持的TTS类型: cosyvoice_stream`**：确认 `cosyvoice_stream.py` 位于 `core/providers/tts/` 目录且文件名与 `type` 一致。
- **有声音但语速/音调异常**：检查 CosyVoice3 服务端是否输出 24000Hz、单声道、16-bit PCM；`format` 必须是 `pcm`。
- **首句延迟高**：首句需要等待服务端生成第一个音频块，可检查服务端是否已做模型预热，或适当降低服务端并发数以保证 RTF < 1。
- **不要提交真实密钥**：`data/.config.yaml`、`config.yaml` 中不要提交真实 API Key，`data/` 目录通常已被 `.gitignore` 忽略。
