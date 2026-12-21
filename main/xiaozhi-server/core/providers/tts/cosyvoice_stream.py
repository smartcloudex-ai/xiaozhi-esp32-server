"""
CosyVoice3 流式 TTS 适配器（HTTP chunked PCM）。

对接独立部署的 CosyVoice3 FastAPI TTS 服务：
  POST /tts
  Content-Type: application/json
  body: {"text": "...", "format": "pcm"}
  响应: audio/pcm, Transfer-Encoding: chunked, pcm_s16le / 24000 Hz / 单声道

适配器逐块接收 PCM，按 60ms 帧编码为 Opus 推送到 xiaozhi 的音频队列，
设备端可边生成边播放（InterfaceType.SINGLE_STREAM）。

配置示例（config.yaml 或 data/.config.yaml）：
  selected_module:
    TTS: CosyVoice3StreamTTS
  TTS:
    CosyVoice3StreamTTS:
      type: cosyvoice_stream
      url: "http://127.0.0.1:8000/tts"
      headers:
        Authorization: "Bearer 你的API密钥"
      params:
        format: "pcm"
      output_dir: tmp/
      tts_timeout: 120
"""

import asyncio
import os
import queue
import time
import traceback

import aiohttp
import requests

from config.logger import setup_logging
from core.providers.tts.base import TTSProviderBase
from core.providers.tts.dto.dto import ContentType, InterfaceType, SentenceType
from core.utils import opus_encoder_utils, textUtils
from core.utils.tts import MarkdownCleaner

TAG = __name__
logger = setup_logging()


class TTSProvider(TTSProviderBase):
    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        self.interface_type = InterfaceType.SINGLE_STREAM
        self.api_url = (
            config.get("url") or config.get("api_url") or "http://127.0.0.1:8000/tts"
        )
        self.headers = dict(config.get("headers") or {})
        self.params = dict(config.get("params") or {})
        self.audio_format = "pcm"
        self.before_stop_play_files = []
        self.current_sentence_id = None

        # 服务端输出 24000Hz 单声道 s16le 原始 PCM，Opus 编码固定 60ms 帧
        self.opus_encoder = opus_encoder_utils.OpusEncoderUtils(
            sample_rate=24000, channels=1, frame_size_ms=60
        )

        # 流式 PCM 缓冲区（用于对齐整帧）
        self.pcm_buffer = bytearray()

    def _build_payload(self, text: str) -> dict:
        payload = {}
        for key, value in self.params.items():
            if key == "text":
                continue
            if isinstance(value, str) and "{prompt_text}" in value:
                value = value.replace("{prompt_text}", text)
            payload[key] = value
        payload["text"] = text
        payload.setdefault("format", "pcm")
        return payload

    def tts_text_priority_thread(self):
        """流式文本处理线程"""
        while not self.conn.stop_event.is_set():
            try:
                message = self.tts_text_queue.get(timeout=1)
                if self.conn.client_abort:
                    logger.bind(tag=TAG).info("收到打断信息，终止TTS文本处理线程")
                    continue
                # 过滤旧消息：检查 sentence_id 是否匹配
                if message.sentence_id != self.conn.sentence_id:
                    continue
                if message.sentence_type == SentenceType.FIRST:
                    # 初始化参数
                    self.current_sentence_id = message.sentence_id
                    self.processed_chars = 0
                    self.tts_text_buff = []
                    self.is_first_sentence = True
                    self.tts_audio_first_sentence = True
                    self.before_stop_play_files.clear()
                elif ContentType.TEXT == message.content_type:
                    if message.content_detail:
                        self.tts_text_buff.append(message.content_detail)
                    while True:
                        segment_text = self._get_segment_text()
                        if not segment_text:
                            break
                        self.to_tts_single_stream(segment_text)

                elif ContentType.FILE == message.content_type:
                    logger.bind(tag=TAG).info(
                        f"添加音频文件到待播放列表: {message.content_file}"
                    )
                    if message.content_file and os.path.exists(message.content_file):
                        # 先处理文件音频数据
                        self._process_audio_file_stream(
                            message.content_file,
                            callback=lambda audio_data: self.handle_audio_file(
                                audio_data, message.content_detail
                            ),
                        )

                if message.sentence_type == SentenceType.LAST:
                    # 处理剩余的文本
                    self._process_remaining_text_stream(True)

            except queue.Empty:
                continue
            except Exception as e:
                logger.bind(tag=TAG).error(
                    f"处理TTS文本失败: {str(e)}, 类型: {type(e).__name__}, 堆栈: {traceback.format_exc()}"
                )

    def _process_remaining_text_stream(self, is_last=False):
        """处理剩余的文本并生成语音
        Returns:
            bool: 是否成功处理了文本
        """
        full_text = "".join(self.tts_text_buff)
        remaining_text = full_text[self.processed_chars :]
        if remaining_text:
            segment_text = textUtils.get_string_no_punctuation_or_emoji(remaining_text)
            if segment_text:
                self.to_tts_single_stream(segment_text, is_last)
                self.processed_chars += len(full_text)
            else:
                self._process_before_stop_play_files()
        else:
            self._process_before_stop_play_files()

    def to_tts_single_stream(self, text, is_last=False):
        try:
            original_text = text
            text = MarkdownCleaner.clean_markdown(text)
            if self._correct_words_pattern:
                text = self._correct_words_pattern.sub(
                    lambda m: self.correct_words[m.group(0)], text
                )
            try:
                asyncio.run(self.text_to_speak(text, is_last))
                logger.bind(tag=TAG).info(f"语音生成成功: {original_text}")
            except Exception as e:
                logger.bind(tag=TAG).warning(
                    f"语音生成失败: {original_text}，错误: {e}"
                )
        except Exception as e:
            logger.bind(tag=TAG).error(f"Failed to generate TTS file: {e}")

    async def text_to_speak(self, text, is_last):
        """流式消费 POST /tts 的 PCM 分块，逐帧编码为 Opus 推送"""
        payload = self._build_payload(text)
        sentence_id = getattr(self, "current_sentence_id", None)

        frame_bytes = int(
            self.opus_encoder.sample_rate
            * self.opus_encoder.channels  # 1
            * self.opus_encoder.frame_size_ms
            / 1000
            * 2
        )  # 16-bit = 2 bytes
        try:
            timeout = aiohttp.ClientTimeout(total=self.tts_timeout)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    self.api_url, json=payload, headers=self.headers or None
                ) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        logger.bind(tag=TAG).error(
                            f"CosyVoice3 TTS请求失败: {resp.status}, {body[:300]}"
                        )
                        self.tts_audio_queue.put(
                            (SentenceType.LAST, [], None, sentence_id)
                        )
                        return

                    self.pcm_buffer.clear()
                    self.tts_audio_queue.put(
                        (
                            SentenceType.FIRST,
                            [],
                            self._restore_original_text(text),
                            sentence_id,
                        )
                    )

                    # 逐块读取服务端返回的 s16le PCM
                    async for chunk in resp.content.iter_any():
                        if getattr(self.conn, "client_abort", False):
                            logger.bind(tag=TAG).info(
                                "收到打断信号，停止读取CosyVoice3音频流"
                            )
                            self.pcm_buffer.clear()
                            return
                        data = chunk[0] if isinstance(chunk, (list, tuple)) else chunk
                        if not data:
                            continue

                        self.pcm_buffer.extend(data)

                        while len(self.pcm_buffer) >= frame_bytes:
                            frame = bytes(self.pcm_buffer[:frame_bytes])
                            del self.pcm_buffer[:frame_bytes]

                            self.opus_encoder.encode_pcm_to_opus_stream(
                                frame,
                                end_of_stream=False,
                                callback=self.handle_opus,
                            )

                    # flush 剩余不足一帧的数据
                    if self.pcm_buffer:
                        self.opus_encoder.encode_pcm_to_opus_stream(
                            bytes(self.pcm_buffer),
                            end_of_stream=True,
                            callback=self.handle_opus,
                        )
                        self.pcm_buffer.clear()

                    # 如果是最后一段，输出音频获取完毕
                    if is_last:
                        self._process_before_stop_play_files()

        except Exception as e:
            logger.bind(tag=TAG).error(f"CosyVoice3 TTS请求异常: {e}")
            self.tts_audio_queue.put((SentenceType.LAST, [], None, sentence_id))

    def audio_to_pcm_data_stream(self, audio_file_path, callback=None):
        """音频文件转换为PCM编码，使用24kHz采样率"""
        from core.utils.util import audio_to_data_stream

        return audio_to_data_stream(
            audio_file_path,
            is_opus=False,
            callback=callback,
            sample_rate=24000,
            opus_encoder=None,
        )

    def audio_to_opus_data_stream(self, audio_file_path, callback=None):
        """音频文件转换为Opus编码，使用24kHz采样率和自己的编码器"""
        from core.utils.util import audio_to_data_stream

        return audio_to_data_stream(
            audio_file_path,
            is_opus=True,
            callback=callback,
            sample_rate=24000,
            opus_encoder=self.opus_encoder,
        )

    async def close(self):
        """资源清理"""
        await super().close()
        if hasattr(self, "opus_encoder"):
            self.opus_encoder.close()

    def to_tts(self, text: str) -> list:
        """非流式TTS处理，返回 Opus 编码后的音频数据列表（可用于测试）"""
        start_time = time.time()
        text = MarkdownCleaner.clean_markdown(text)
        if self._correct_words_pattern:
            text = self._correct_words_pattern.sub(
                lambda m: self.correct_words[m.group(0)], text
            )

        payload = self._build_payload(text)

        try:
            with requests.post(
                self.api_url,
                json=payload,
                headers=self.headers,
                timeout=self.tts_timeout,
            ) as response:
                if response.status_code != 200:
                    logger.bind(tag=TAG).error(
                        f"CosyVoice3 TTS请求失败: {response.status_code}, {response.text[:300]}"
                    )
                    return []

                logger.info(
                    f"CosyVoice3 TTS请求成功: {text}, 耗时: {time.time() - start_time}秒"
                )

                opus_datas = []
                pcm_data = response.content

                frame_bytes = int(
                    self.opus_encoder.sample_rate
                    * self.opus_encoder.channels
                    * self.opus_encoder.frame_size_ms
                    / 1000
                    * 2
                )

                for i in range(0, len(pcm_data), frame_bytes):
                    frame = pcm_data[i : i + frame_bytes]
                    if len(frame) < frame_bytes:
                        frame = frame + b"\x00" * (frame_bytes - len(frame))

                    self.opus_encoder.encode_pcm_to_opus_stream(
                        frame,
                        end_of_stream=(i + frame_bytes >= len(pcm_data)),
                        callback=lambda opus: opus_datas.append(opus),
                    )

                return opus_datas

        except Exception as e:
            logger.bind(tag=TAG).error(f"CosyVoice3 TTS请求异常: {e}")
            return []
