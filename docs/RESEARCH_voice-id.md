# Voice ID: which voice in a recording is the owner's

Post-call needs to know which diarized voice in a recording is the owner's, so it can tell the owner's
promises from everyone else's. Recorder name labels are guesses. When attribution fails today, the owner
gets a "which voice is you?" card, and answering it re-runs the whole LLM extraction of the call. This
note covers how voice assistants solve speaker recognition, what we measured on our own recordings, and
what is built (shadow only).

## How voice assistants do it

Apple's "Personalized Hey Siri" ([Apple Machine Learning Research](https://machinelearning.apple.com/research/personalized-hey-siri))
keeps two problems apart. Detecting the trigger phrase is one model. Deciding *who* spoke is speaker
recognition: a neural network maps an utterance to a fixed-length **speaker vector** (an embedding). The
device keeps a **profile** of such vectors and accepts a new utterance when its vector scores close enough
to the profile. The threshold trades false accepts against false rejects. The profile comes from **explicit
enrollment** (a few phrases at setup) and **implicit enrollment** (later, high-confidence utterances are added
over time, up to a bounded set). That covers other rooms, moods and microphones, and slow change in the voice.
Apple notes that text-independent speech (any words), which is our case, is harder than a fixed phrase and
needs more audio per decision.

## Our version

- **Profile:** one vector per recording in which the owner *confirmed* their voice: they edited or labelled
  the recording in Pocket themselves (`owner_edited_at` in meta.json), or they answered a which-voice card.
  The latest 50 are kept. Recorder name guesses are never used.
- **Per call:** each diarized speaker's longest turns, up to 60 s in total, are embedded by speechbrain
  ECAPA-TDNN ([model](https://huggingface.co/speechbrain/spkrec-ecapa-voxceleb), 0.8% EER on VoxCeleb1;
  [paper](https://arxiv.org/abs/2005.07143)) on CPU, and scored by cosine similarity to the profile's centroid.
  A speaker with under 8 s of speech is not scored.
- **Decision:** assign the top voice only when it scores **0.70 or more and leads the runner-up by 0.15 or more**.
  Otherwise abstain, still naming the likely voice. The owner is in nearly every recording, so the question is
  always *which* voice, never *whether*.

## Measured

Held-out test on owner-confirmed recordings: 53 qualified, 8 built the profile, 30 were scored. One job
under the heavy wrapper (2 cores, memory capped).

- Separation: the owner's voice scored median 0.853 (min 0.395); other speakers scored median 0.383 (max 0.798).
  The owner's voice was the top score on 29 of 30 recordings.

| threshold | margin | correct | wrong | abstain |
|---|---|---|---|---|
| 0.60 | 0.10 | 24 | 0 | 6 |
| 0.65 | 0.15 | 23 | 0 | 7 |
| **0.70** | **0.15** | **22** | **0** | **8** |
| 0.75 | 0.15 | 20 | 0 | 10 |

- The abstains are real hard cases: a close second voice (a relative, or the recorder splitting one person in
  two), group calls, and noisy audio. The one recording where the owner was not the top voice falls below the
  threshold and abstains; it is never mis-assigned.
- Cost per recording: median 18 s CPU (max 53 s), peak RAM 1.8 GB, and **0 LLM tokens**. Today, every
  which-voice answer re-runs a full LLM extraction, about 7k input tokens on our average call.
- Two traps found and handled. The recorder sometimes writes one "turn" over an hour long, so each speaker's
  audio is capped at 60 s. Decoding a whole long file at once broke a 4 GB memory cap, so each clip is decoded
  on its own (`ffmpeg -ss/-t`).

## What is built (shadow)

- `scripts/postcall/voiceprint.py` is stdlib only. It holds the decision, clip planning, the profile and the
  confirmed-set selection, plus `enroll` / `shadow` / `report` commands. `shadow` scores processed calls
  newest first, skips recordings that are in the profile, and appends one line per (call, content hash) to
  `<state>/voiceprint/shadow.jsonl`, with scores, runner-up, margin and decision. It changes no card and no label.
- `scripts/postcall/voice_embed.py` runs in its own venv as a child process, through the heavy wrapper
  (`VOICEPRINT_PYTHON`, `VOICEPRINT_HEAVY`). Pinned: speechbrain 1.1.2 and torchaudio 2.11.0, with torch 2.11.0
  reused from the system site-packages. The venv is 44 MB and the model about 80 MB.
- `report` counts assigned and abstained calls, and agreement or disagreement with what the owner confirmed
  for the same call. Going live (auto-assign with evidence, and naming the likely voice on the card below the
  threshold) is a separate decision after the shadow period.
