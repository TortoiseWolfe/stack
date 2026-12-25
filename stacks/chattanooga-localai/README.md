# LocalAI

[LocalAI](https://localai.io) serving one speech model, `parakeet-meeting`:
transcription with speaker labels, on CPU. Nextcloud Talk transcripts use it.

Private. There is no Traefik router and no published port; callers reach it on
`internal_network` at `http://<INSTANCE_NAME>-localai:8080/v1` with
`Authorization: Bearer <LOCALAI_API_KEY>`.

## First start

`setup.sh` installs the `parakeet-lowmem` backend and two model files (about
380 MB, sha256-checked) into volumes, then writes `parakeet-meeting.yaml`. The
first start downloads them; later starts skip what is already there. `/readyz`
answers before the backend finishes installing, so check the log for the
`parakeet-meeting` model before pointing a caller at it.

`parakeet-lowmem` is a build of the upstream parakeet backend that keeps a
one-hour recording under the 2560M limit. Raise `MEM_LIMIT_LOCALAI` for
recordings much longer than that.

## Callers

A caller that forwards the request's `Authorization` header to LocalAI, as the
Nextcloud stack's speech proxy does, needs its own access key set to this
stack's `LOCALAI_API_KEY`.
