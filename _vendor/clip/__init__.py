"""`clip` 的最小兼容层 —— 让 ultralytics 的 `import clip` 能成功。

**为什么需要这个**
ultralytics 8.4.225 的 `nn/text_model.py` 顶层写着：

    try:
        import clip
    except ImportError:
        checks.check_requirements("git+https://github.com/ultralytics/CLIP.git")
        import clip

那个 `clip` 包（OpenAI CLIP 官方仓库）**只用来做 tokenize** ——
`MobileCLIPTS.__init__` 最后一行是 `self.tokenizer = clip.clip.tokenize`，
而真正的文字编码器是 `mobileclip2_b.ts`（TorchScript，我们本地有）。

离线装不上那个 git 包（要联网 clone），所以这里用
**open_clip_torch** 的 BPE tokenizer 顶替 ——
两者用的是**同一套** OpenAI CLIP 的 BPE 词表
（`bpe_simple_vocab_16e6.txt.gz`），行为一致。
另一条常见做法也是装 open-clip-torch，同一条路。

**这个包只提供 ultralytics 实际用到的那一个函数**：
`clip.clip.tokenize(texts, truncate=True) -> Tensor`。

它**不会**下载任何权重 —— open_clip 的 BPE 词表是随 wheel 一起装好的。
"""
from __future__ import annotations

import torch

__version__ = "0.1.0-minimedia-shim"


def tokenize(texts, truncate: bool = True) -> torch.Tensor:
    """把文本转成 CLIP 的 token 张量。

    Args:
        texts: 字符串或字符串列表。
        truncate: True = 超过上下文长度就截断；False = 报错。
            ultralytics 传 False 时期望抛 RuntimeError。

    Returns:
        形状 (batch_size, context_length) 的 LongTensor。
    """
    import open_clip.tokenizer as _t

    if isinstance(texts, str):
        texts = [texts]

    # open_clip 的 tokenize 不认 truncate 参数，超长会自己截断。
    # 这里按 ultralytics 的语义补上：truncate=False 时超长要报错。
    context_length = getattr(_t, "DEFAULT_CONTEXT_LENGTH", 77)
    if not truncate:
        for t in texts:
            # 用**更长的 context_length** 去 tokenize，
            # 再看实际用掉的 token 数有没有超过 context_length。
            # （直接用 context_length tokenize 的话超长会被截断，看不出来。）
            long_ctx = context_length * 8
            ids = _t.tokenize([t], context_length=long_ctx)[0]
            used = int((ids != 0).sum()) - 1  # 减去 EOS
            if used > context_length:
                raise RuntimeError(
                    f"Input {t!r} is too long for context length {context_length}"
                )

    return _t.tokenize(texts, context_length=context_length)


class _ClipModule:
    """模拟官方 clip 包里的 `clip.clip` 那一层。

    ultralytics 调的是 `clip.clip.tokenize(...)`（两层），
    所以这里要有一层 `clip.clip`。
    """

    tokenize = staticmethod(tokenize)
    load = None  # 明确不支持：会下载权重，离线不能用


# 官方包的用法是 `import clip` 然后 `clip.clip.tokenize(...)`
clip = _ClipModule()
