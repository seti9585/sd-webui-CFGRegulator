# sd-webui-CFGRegulator

**EN** | [日本語](#日本語)

Post-CFG limiter for Stable Diffusion WebUI (Forge-based).
Measures the total correction that stacked guidance extensions add on top of plain CFG,
and hard-clamps it to a multiple of the base guidance magnitude.

Not an optimizer. Like an audio limiter, it does not search for a best setting —
it only pulls back whatever exceeds the ceiling.

> Alone, this extension does almost nothing. It becomes meaningful only when several guidance extensions are stacked.

---

## Installation

**Extensions → Install from URL:**

```
https://github.com/seti9585/sd-webui-CFGRegulator
```

---

## How it works

The extension registers two hooks that bracket the guidance chain.

| Component | Hook | Priority | Role |
| --- | --- | --- | --- |
| Sentinel | pre-CFG | 12.5 | Runs before the guidance extensions. Records the plain CFG output. No UI. |
| Regulator | post-CFG | 16.5 | Runs at the end of the chain. Measures the accumulated correction and clamps it. |

The two are separate components because they must sit on opposite sides of the chain; they share state through a module-level dict.

Both expose a `_sd_webui_priority` attribute and are inserted at their fixed position rather than appended in extension load order. This matters more here than for a single-hook extension: the measurement is only meaningful if the sentinel really did run before every guidance extension and the regulator really did run after all of them. If the bracket is broken, the regulator measures an incomplete correction and clamps against it, which produces a wrong result silently rather than an error.

Note that `sorting_priority` is a different thing. It controls only the display order of the UI accordion and has no effect on callback execution order — without explicit insertion, that order follows alphabetical extension load order.

The authoritative record of actual call order is the sampling-time chain dump emitted by [sd-webui-FreSca](https://github.com/seti9585/sd-webui-FreSca), which lists every registered post-CFG hook in the order it runs. Confirming that the regulator appears last in that dump is the quickest way to verify the bracket is intact.

---

## Algorithm

```
base  = uncond + CFG × (cond − uncond)   →  recorded by the sentinel
G     = base − uncond                    →  base guidance vector
delta = final − base                     →  total correction from the stack

if ‖delta‖ > k × ‖G‖:
    final = base + delta × (k × ‖G‖ / ‖delta‖)
```

The ceiling is **relative**, not absolute. The natural size of the correction varies across
steps (large early, small late), so a fixed absolute limit would be off target at both ends.
Scaling against `‖G‖` lets the reference stretch and shrink automatically.

The direction of `delta` is preserved; only its magnitude is reduced. Norms are taken over
the whole image (per sample within a batch) and are rank-agnostic, so both 4-dimensional
SDXL latents and 5-dimensional DiT latents are handled. If the base guidance is degenerate
(‖G‖ below 0.0000001) clamping is skipped, to avoid division by zero.

---

## Parameters

| Parameter | Range / Default | Effect |
| --- | --- | --- |
| Stack Correction Limit (k) | 0.0–4.0 / **1.0** | How much correction the stack may add, relative to the base CFG push. **k = 0.0** strips all of it (equivalent to plain CFG). **Lower values clamp harder** — breakdown stops, but the extensions also stop mattering. **k = 2.0 and above** is effectively no intervention. The default 1.0 permits the stack to add as much as the base guidance itself. |

---

## Scope

Covers the post-CFG chain only — TCFG, Skimmed CFG, Difference CFG, APG, CFG-Zero*, FreSca,
MaHiRo, CFG Norm. NAGuidance patches attention layers inside model evaluation, and
Differential Diffusion works on masks; both are outside this path and are unaffected.

---

## Tuning

Sweep `k` over 0.0 / 0.5 / 1.0 / 2.0 with the XYZ Grid. A single grid shows where the
breakdown stops and where the extensions stop having any effect.

---

## Debug output

Set the environment variable `SD_WEBUI_SETI_DEBUG` before launching:

| Value | Effect |
| --- | --- |
| 0 (or unset) | No debug output |
| 1 | Registration logging for both the sentinel and the regulator, including the resolved priority of each |

Output goes to both the module logger and stderr, because some backends suppress module-level logger output.

---

## Requirements

Forge backend required — reForge, Forge Classic, Forge Neo, or Forge.
A1111 has no sampler pre/post-CFG hooks and is not supported.

---

# 日本語

**[English](#sd-webui-cfgregulator)** | 日本語

Forge 系 WebUI 向け Post-CFG リミッター拡張機能。
スタックしたガイダンス拡張が素の CFG に上乗せした補正量の合計を計測し、
基準ガイダンスの大きさの何倍かでハードクランプします。

最適化器ではありません。オーディオのリミッターと同じく、最良の設定を探す装置ではなく、
上限を超えた分だけ押し戻すだけの装置です。

> 単独使用では実質何もしません。複数のガイダンス拡張を併用したときにだけ意味を持ちます。

---

## インストール

**Extensions → Install from URL:**

```
https://github.com/seti9585/sd-webui-CFGRegulator
```

---

## 仕組み

ガイダンスチェーンを挟み込む形で、2 つのフックを登録します。

| コンポーネント | フック | 優先度 | 役割 |
| --- | --- | --- | --- |
| Sentinel | pre-CFG | 12.5 | ガイダンス拡張より前で動作。素の CFG 出力を記録するだけ。UI なし。 |
| Regulator | post-CFG | 16.5 | チェーンの最後で動作。合計補正量を計測してクランプする。 |

両者はチェーンの反対側に配置される必要があるため、別コンポーネントに分かれています。状態はモジュール内の共有 dict で受け渡します。

いずれも `_sd_webui_priority` 属性を持ち、拡張機能のロード順で末尾に追加されるのではなく、固定位置に挿入されます。単一フックの拡張機能よりも、ここでは順序の重要度が高くなります。計測が意味を持つのは、Sentinel が本当に全ガイダンス拡張より前で動き、Regulator が本当に全部より後で動いた場合だけだからです。この挟み込みが崩れると、Regulator は未完成の補正量を計測してクランプすることになり、エラーではなく静かに誤った結果を返します。

`sorting_priority` は別物である点に注意してください。UI アコーディオンの表示順のみを制御し、コールバックの実行順序には影響しません。明示的な挿入を行わない場合、実行順序はアルファベット順のロード順に従います。

実際の呼び出し順序を示す正式な記録は、[sd-webui-FreSca](https://github.com/seti9585/sd-webui-FreSca) がサンプリング時に出力するチェーンダンプです。登録済みの全 post-CFG フックが実行順に列挙されます。挟み込みが保たれているかを確認する最短手段は、そのダンプで Regulator が最後に来ているかを見ることです。

---

## アルゴリズム

```
base  = uncond + CFG × (cond − uncond)   →  Sentinel が記録
G     = base − uncond                    →  基準ガイダンスベクトル
delta = final − base                     →  スタックによる合計補正

もし ‖delta‖ > k × ‖G‖ なら:
    final = base + delta × (k × ‖G‖ / ‖delta‖)
```

上限は絶対値ではなく**相対値**です。補正の自然な大きさはステップごとに変動する
（序盤は大きく、終盤は小さい）ため、固定の絶対上限では両端で的外れになります。`‖G‖` を基準にすることで、基準そのものが自動で伸縮します。

`delta` の向きは保たれ、大きさだけが縮められます。ノルムは画像全体で 1 つ
（バッチ内はサンプルごと）計測し、ランク非依存であるため、4 次元の SDXL 潜在と
5 次元の DiT 潜在の両方に対応します。基準ガイダンスが縮退している場合
（‖G‖ が 0.0000001 未満）はクランプをスキップし、ゼロ除算を回避します。

---

## パラメータ

| パラメータ | 範囲 / 既定値 | 動かすと |
| --- | --- | --- |
| Stack Correction Limit (k) | 0.0〜4.0 / **1.0** | 素の CFG の補正量に対して、スタックの補正をどこまで許すか。**k = 0.0** で補正を全部剥がす（素の CFG と同等）。**小さくするほど強く締まる**（破綻は止まるが、拡張の効きも薄れる）。**k = 2.0 以上**でほぼ介入なし。既定値 1.0 は「基準ガイダンスと同量までの上乗せを許す」控えめな値です。 |

---

## 対象範囲

Post-CFG チェーンのみが対象です — TCFG / Skimmed CFG / Difference CFG / APG /
CFG-Zero* / FreSca / MaHiRo / CFG Norm。NAGuidance はモデル評価内部の attention 層を
パッチし、Differential Diffusion はマスクに作用するため、いずれもこの経路の外側にあり
影響を受けません。

---

## 調整方法

XYZ Grid で `k` を 0.0 / 0.5 / 1.0 / 2.0 とスイープしてください。
どの帯で破綻が収まり、どの帯から拡張の効きが死ぬかが 1 枚で分かります。

---

## デバッグ出力

起動前に環境変数 `SD_WEBUI_SETI_DEBUG` を設定します。

| 値 | 動作 |
| --- | --- |
| 0（または未設定） | デバッグ出力なし |
| 1 | Sentinel・Regulator 双方の登録時ログ（解決された優先度を含む） |

一部のバックエンドがモジュールレベルのロガー出力を抑制するため、出力はモジュールロガーと stderr の両方に送られます。

---

## 動作要件

Forge 系バックエンドが必要です — reForge / Forge Classic / Forge Neo / Forge。
A1111 にはサンプラーの pre/post-CFG フックが存在しないため、非対応です。

---

## ライセンス

MIT License
