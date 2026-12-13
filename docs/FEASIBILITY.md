# Feasibility and evidence

**Decision.** Keep Python as the offline authority for history and operation records. The P2 Swift Companion reads independently published, account-scoped metadata. The main uncertainty is whether a supported client integration can identify the exact account, conversation, source message and effect. A longer implementation schedule cannot guarantee that visibility.

## Reference and scope

The [tagged history](https://github.com/X1a0He/X1a0HeWeChatPlugin/blob/2.18.0/change-log.md) describes features added across releases. The [build table](https://github.com/X1a0He/X1a0HeWeChatPlugin/blob/2.18.0/README.md) lists build 270604 with 2.17.0/2.17.1 and lists 270641–270645 and 270688–270689 with 2.18.0. The [2.18.0 release](https://github.com/X1a0He/X1a0HeWeChatPlugin/releases/tag/2.18.0) is the comparison target. None of these pairs is an acceptance result for this project.

Prior static inspection of the published release identified a service, a separate client-side component, session routing, durable operations, reference checks and a distinction between submission and delivery. This informs the questions we test. Public names, static calls and release notes do not prove runtime success. The design below uses our own API contracts, code and fixtures. No private client interface is a dependency.

## Three critical experiments

| Question | Offline observation and reproducible check | Remaining client experiment and stop condition |
| --- | --- | --- |
| Can we target one account? | The profile identifies the configured account. A visible window alone cannot prove a live session. [Scope tests](../tests/test_operation_receipts.py) exercise changed and missing account bindings, including queued work. An operation key alone cannot authorize a different actor. | With separately authorized test profiles, enumerate capabilities and map each visible session to a stable actor and login generation. Require one eligible match at both preview and execution. Stop on duplicates, logout or a generation change. |
| Can we quote one message? | [Inbound conversion](../src/wechat_mcp/reply/sources.py) prefers a local row ID. [HistoryReader](../src/wechat_mcp/db/reader.py) also exposes positive server IDs and conversation-scoped lookup. [Reference tests](../tests/test_operation_receipts.py) distinguish same-body messages and conflicting quote IDs. A reply hint in a transport request proves intent only. | Require a supported quote action and verify the actual quoted parent in a separate readback. Refuse a stale, deleted, ambiguous or wrong-conversation source. Never downgrade to unquoted text. |
| Can we fetch an original? | The [media fixture](../tests/test_media.py) supplies local, missing and derived resources. The [manager](../src/wechat_mcp/db/media.py) can re-read availability. Its preferred available resource can be a fallback. A fresh file and matching source, size, variant and content checks are needed before an original claim. | With a permitted test attachment, observe absence, explicitly authorize acquisition, and recheck the same source under a deadline. Report unavailable if the client exposes no supported action. Timeout, a changed source, a thumbnail or a partial file cannot prove an original. |

The three experiments constrain independent design. Local consistency is testable now. P3 proves routing between synthetic profiles and detects a mismatched quoted parent in local fixtures. Live account identity, native behavior and remote acquisition remain unverified. The public quote and download tools continue to report unsupported until the corresponding experiments pass.

## What the P3 experiment establishes

[Two separate MCP servers](../tests/messaging/test_action_stdio.py) received synthetic profiles with identical conversation IDs, matching texts and overlapping server IDs. A confirmation from the first could not apply an action on the second. Two workers using a single profile also contended for one key without duplicating the modeled change. This verifies routing after registration. It cannot show whether an installed app supports more than one concurrent login.

The [quote checks](../tests/messaging/test_quote_proof.py) use synthetic database rows, independently of the [action rehearsal](MESSAGE_ACTIONS.md). They test accepted and rejected parent references, including group identity. A snapshot parser cannot establish whether a client exposes the action or generates this representation. Before any live test, require separate authorization and a supported way to prove the selected client, target and resulting record.

## What the P4 experiment establishes

The [private worker](MEDIA_JOBS.md) can prove a local read, an exact copy or a synthetic cache transition. The implementation separates three observations.

1. A normal image or thumbnail can exist while an HD variant is absent. The ordinary local selector reports the bytes it chose. Even an HD name with a matching advertised length has no native verification.
2. A test publisher can supply a new artifact whose conversation, message, variant, size, digest and timing all match the reviewed request. A missing permission, changed input, stale revision or interrupted transaction can be tested without a network. Registered profiles have no such publisher.
3. The privacy-filtered history, attributed favorites and media index support local search and export independently of native writes. Attachment names alone cannot prove the identity of returned bytes. A voice transcript already in the fixture is labeled separately from any locally prepared text.

The two-frame GIF fixture is independently decodable. The MP4 fixture tests container identity and byte preservation only. No playback compatibility, live sticker library, production note schema, real cache population or supported client cancellation has been established. The [P4 checks](ACCEPTANCE.md#p4--media-jobs) keep these gates separate.

## What the P5 experiment establishes

A registered, generated snapshot supports typed identity search when the source supplies categories, explicit profile fields, scoped group rosters, partial timeline data and ordered favorite attachments. Missing roles, location, interactions or file provenance remain unknown. The [picker](SOCIAL.md#try-the-demo) exercises identity selection in a terminal. Desktop integration has its own P6 gate.

The same scoped reader and disposable fixtures can verify audience expansion, parent comments, ownership, a 100-member limit and mixed item outcomes. An interrupted rehearsal can be checked against independent data after restart. This depends on an atomic private store. A remote client would require separate correlation and evidence of the exact effect. A code image containing inert text establishes no join capability. The [P5 checks](ACCEPTANCE.md#p5--social-workspace) provide no evidence of live friendship, membership, visibility to a recipient, post distribution or a native note schema.

## What the P6 experiment establishes

A separate SwiftUI window can present a reviewed rule plan, switch exact login views, show local alerts and protect owners from stale replies. A real pair of Swift executables and a Python parent communicated over inherited pipes in the [offline window check](DESKTOP.md#verify-the-window). No UI scripting of another process is required. The check exercises keyboard menu targets and accessibility lock actions. A human screen-reader session remains untested.

An explicit observation is enough to test decisions, receipt recovery, roster differences, masking and duplicate handling. It cannot prove that a client supplied a recall tip, a payment was settled, a membership change was authorized remotely or a reply reached another account. The player check decodes a fixture and inspects its mute state. No site or external alert service participates. See the [individual limits](ACCEPTANCE.md#p6--desktop-workspace).

## Options considered

| Route | Evidence and value | Limit and fallback |
| --- | --- | --- |
| Local reader, import and export | Existing fixtures exercise SQL snapshots, archives, media and read scopes. This path works with the companion absent. | A missing or stale snapshot says nothing about remote existence. Report source and freshness. |
| Configured HTTP or command adapter | Existing transports allow synthetic contract tests without accounts. A legacy success is a claim by an adapter. | The adapter may never supply an outbound server ID. Keep uncertain submissions pending investigation and never infer recipient delivery. |
| Supported desktop actions in an optional companion | Apple's [Accessibility API](https://developer.apple.com/documentation/applicationservices/axuielement) is a candidate for user-authorized discovery. Only elements actually exposed by the selected app and build can qualify. | A shared display name, a screenshot, keyboard focus or a staged draft cannot establish identity or submission. Disable on uncertainty. Never require weaker system protections. |
| Authenticated MCP client connectivity | The P2 adapter uses the [MCP transports specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) for Streamable HTTP with origin validation, loopback binding and session ownership. | Stdio, legacy SSE and REST remain distinct. The HTTP profile is explicit. No service starts on import. |
| Client patching or reliance on an opaque binary | No reproducible compatibility or support contract established. | Excluded. Use independent views and supported actions, or report unavailable. |

## Compatibility evidence

Record OS, architecture, distribution, client build, companion protocol, actor scope, observed capability and result per action. A passing read probe enables only that read. Re-test after any change. Never infer desktop support from Windows read tests, remote delivery from a local entry, or client behavior from an offline fixture.

The [offline kit](MAINTENANCE.md#verify-a-local-build) records the exact Git commit, artifact hashes, local toolchain, runtime, protocol versions, synthetic actor scopes and per-action observations. Its fixture build is `demo-v1`. Its client build remains null. Reopening two profiles, rejecting stale controls and revoking one account demonstrate local isolation. They cannot establish whether a particular WeChat build permits two concurrent logins.

For each future, separately authorized client check, record the product distribution, platform, architecture, exact build, protocol, pseudonymous actor scope, capability, expected postcondition, observed outcome, evidence reference and date. Keep failures and unknowns. Verify installation and distribution independently. No client combination is approved by this document.
