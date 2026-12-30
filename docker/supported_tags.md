# msmonitor-center download channels and tag history

## Download channels

| Channel | Scope | Availability |
| --- | --- | --- |
| [AscendHub](https://www.hiascend.com/en/developer/ascendhub) | Primary release channel | No published Ubuntu or openEuler tag has been verified. Use the [source build instructions](center/OVERVIEW.md#quick-start). |
| Huawei Cloud SWR (cn-north-4) | Historical build | The deployment guide references the image below. Access may require authentication. |

## Historical tags

| Tag | Image reference | Source |
| --- | --- | --- |
| `master-87d7650056df` | `swr.cn-north-4.myhuaweicloud.com/mindstudio-image/msmonitor-center:master-87d7650056df` | Earlier deployment guide. Pull availability unverified. |

## Current build tags

The [generated tag table](center/OVERVIEW.md#image-tags-and-dockerfiles) shows quarterly examples for both OS and Python combinations. Daily tags use a UTC timestamp in place of the version. The final field identifies the source branch.
Only add a release to the history after verifying the pull. Record each channel, full image reference and digest, and retain older entries.
