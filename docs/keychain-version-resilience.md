# macOS Keychain version resilience and defensive operator checks

**Status:** Research note for [`frdminc/aiuse#30`](https://github.com/frdminc/aiuse/issues/30)

**Related:** [`macos-keychain-trust.md`](macos-keychain-trust.md) · [`macos-keychain-trust-plan.md`](macos-keychain-trust-plan.md)

This document synthesizes Apple documentation, `security(1)`, Apple Developer
Forums guidance, open-source `securityd` behavior, and public issue reports on
why macOS Keychain prompts recur after app or CLI updates—even when the
installation path stays the same—and lays out defensive verification checks and
user-side remediation trade-offs. All examples use placeholders
(`<service-name>`, `<account-name>`, `<TEAM_ID>`, `/Applications/<App>.app`)
rather than real keychain item names or credentials.

> **Scope and non-goals:** This guide focuses on understanding macOS Keychain
> trust boundaries and verifying legitimate prompts before approving them. It
> does **not** recommend bypassing, auto-clicking, or suppressing macOS Keychain
> authorization prompts, disabling Gatekeeper/SIP, or re-signing third-party
> vendor apps.

---

## 1. Summary of cause: why prompts return after updates

A stable path such as `/Applications/<App>.app` does not prevent recurring
Keychain prompts. On macOS, two distinct Keychain implementations exist—the
legacy **file-based keychain** (such as `~/Library/Keychains/login.keychain-db`)
and the **data protection keychain** (shown as iCloud Keychain or Local Items)—
each with its own access-control model ([Apple TN3137][tn3137]).

Most desktop apps, Electron apps, and CLI tools that trigger recurring "Always
Allow" dialogs are using the **file-based keychain**. Access to a file-based
keychain item is governed by **two separate gates** that a caller must both
satisfy ([Apple Developer Forums #857304][adf-857304],
[Apple Developer Forums #856050][adf-856050]):

1. **Trusted-application ACL (`SecAccess` / `SecTrustedApplication`):** An
   access control list entry on the item records each authorized caller's path
   and its **code-signing designated requirement (DR)**
   ([Apple `SecAccessCreate`][secaccess],
   [Apple `SecTrustedApplicationCreateFromPath`][sectrusted],
   [Apple TN2206][tn2206]). The filesystem path is primarily a hint; macOS
   evaluates whether the requesting binary satisfies the stored DR
   ([Apple TN3127][tn3127]).
2. **Partition list (`kSecACLAuthorizationPartitionID` / `partition_id`):**
   Introduced in macOS 10.12 Sierra ([OpenRadar #16303][openradar-16303],
   [`security(1)`][sec-man]), this secondary ACL parameter constrains access by
   a signature-derived **partition ID** rather than the arbitrary DR expression
   ([Apple Developer Forums #846505][adf-846505]).

### How code-signing choices affect both gates

| Signing type                                                        | Typical DR (gate 1)                                                                                                                                                     | Partition ID behavior (gate 2)                                                                                                                | Survives rebuild / update?                                                                                        |
| ------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| **Unsigned**                                                        | None ([TN3127][tn3127])                                                                                                                                                 | No stable code identity                                                                                                                       | No                                                                                                                |
| **Ad-hoc / linker-signed** (e.g. `cargo install`, local dev builds) | Pinned to a single build's `cdhash` ([TN3127][tn3127], [TN3126][tn3126])                                                                                                | `cdhash:<HASH>` ([ADF #856050][adf-856050])                                                                                                   | **No** — every rebuild changes the `cdhash`, breaking both gates                                                  |
| **Self-signed local cert**                                          | Matches leaf cert / identifier ([Code Signing Guide][cs-guide-proc])                                                                                                    | Reported as `cdhash:<HASH>` in `securityd` source analysis and testing (`frdminc/aiuse#30` comment pass 3; [ADF #856050][adf-856050] pattern) | **Gate 1 only (partial)** — DR can survive, but a `cdhash:` partition breaks on rebuild                           |
| **Apple Development cert**                                          | `anchor apple generic`, `identifier`, `subject.CN`, WWDR intermediate OID `1.2.840.113635.100.6.2.1` ([TN3127][tn3127])                                                 | `teamid:<TEAM_ID>` (reported from `securityd` `partitionIdForProcess` analysis in `frdminc/aiuse#30` pass 3)                                  | **Yes** across same-team dev rebuilds; **incompatible** with Developer ID / Mac App Store DRs ([TN3127][tn3127])  |
| **Developer ID Application**                                        | `anchor apple generic`, `identifier`, Developer ID CA OID `1.2.840.113635.100.6.2.6`, leaf OID `1.2.840.113635.100.6.1.13`, `subject.OU = <TEAM_ID>` ([TN3127][tn3127]) | `teamid:<TEAM_ID>`                                                                                                                            | **Yes**, if `identifier` and Team ID stay constant and item ACL/partition are preserved                           |
| **Mac App Store**                                                   | `anchor apple generic`, `identifier`, Mac App Store leaf OID `1.2.840.113635.100.6.1.9` ([TN3127][tn3127])                                                              | `teamid:<TEAM_ID>` (or Apple-managed when paired with matching Xcode DR)                                                                      | **Yes**; compatible with Developer ID **only** when the signer embeds a mutually compatible DR ([TN3127][tn3127]) |
| **Apple-signed OS binary / CLI** (e.g. `/usr/bin/security`)         | `anchor apple` + `identifier` ([TN3127][tn3127])                                                                                                                        | `apple:` / `apple-tool:` ([`security(1)`][sec-man], [OpenRadar #16303][openradar-16303])                                                      | **Yes**, across OS updates — but trusting `/usr/bin/security` lets any same-user process read the item            |

### Other common failure modes that look like "version bump broke Always Allow"

- **Clicking "Always Allow" cannot fix a partition miss.** The UI writes to the
  trusted-application ACL, and the password-prompt variant silently fails to
  repair a mismatched `partition_id` ([`anthropics/claude-code#81707`][cc-81707],
  [`snowflakedb/gosnowflake#1847`][gosnowflake-1847]). The macOS Keychain Access
  UI does not display or edit the `partition_id` list ([`claude-code#81707`][cc-81707]).
- **Channel or identifier changes break DRs.** Moving between a Developer ID
  build, an Apple Development build, a Mac App Store build, or an ad-hoc local
  build changes the DR—even at the same path ([TN3127][tn3127]). Changing the
  bundle/signing identifier (for example, `com.example.app` to
  `com.example.app.dev`) also fails the stored `identifier` clause.
- **Versioned paths in ACL entries.** Package managers such as Homebrew Cask
  sometimes install versioned paths under Caskroom; if an ACL pins a versioned
  path rather than a stable symlink or bundle path, updates can trigger prompts
  even when `teamid:` already matches ([`docker/sbx-releases#783`][sbx-783]).
- **Delete-and-recreate writes discard ACLs and partitions.** Calling
  `SecItemDelete` followed by `SecItemAdd` instead of [`SecItemUpdate`][secitemupdate]
  replaces the item and resets its ACL / `partition_id` to the writer's
  defaults, dropping previously authorized apps or `apple-tool:` entries
  ([`anthropics/claude-code#62213`][cc-62213],
  [`anthropics/claude-code#62361`][cc-62361],
  [`steipete/CodexBar#679`][codexbar-679]).
- **Helper binary vs. `.app` mismatch.** When an `.app` bundle creates an item
  without trusting its embedded CLI helper (which has its own signing identifier
  per [TN3127][tn3127]), the CLI prompts on every run
  ([`steipete/CodexBar#679`][codexbar-679]).
- **Locked keychain mistaken for missing/untrusted item.** Calling
  `SecItemDelete` does not require key material, so code that treats
  `errSecInteractionNotAllowed` as "corrupt/missing item" can silently wipe a
  valid credential during a background run ([ADF Security tag discussion][adf-sec-delete]).

> **Important API note:** Apple does not publish a supported public API to
> inspect every internal condition of a `SecTrustedApplication` object, parse
> `kSecACLAuthorizationPartitionID` descriptions, or modify an item's partition
> list ([ADF #846505][adf-846505], [ADF #857304][adf-857304]). Findings about
> `partitionIdForProcess` come from Apple's published Darwin `securityd` source
> ([`securityd/src/clientid.cpp`][clientid-cpp]) and empirical observation, not
> from a guaranteed public contract.

---

## 2. Options comparison

The table below compares user-side and helper-side approaches across mechanism,
security cost, effort, and macOS version compatibility.

| Option                                                                                              | Mechanism                                                                                                                                                                                                                                                                                    | Security cost                                                                                                                                                                                                                                    | Effort                                                                                                                                                                                                  | macOS versions                                                                                                        |
| --------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| **Narrow DR in trusted-app ACL** (`SecAccess` / Keychain Access UI `+`)                             | Stores caller path + DR (e.g., `anchor apple generic` + `identifier` + Team ID) in the item's restricted ACL entry ([TN2206][tn2206], [TN3127][tn3127])                                                                                                                                      | **Low** — least privilege; only matching signer + identifier can read without prompt. Still fails if `partition_id` rejects the caller                                                                                                           | Low (GUI `+` or app's own initial grant)                                                                                                                                                                | All macOS X / macOS versions (file-based keychain)                                                                    |
| **"Allow all applications" (`-A` / UI radio)**                                                      | Sets the restricted ACL entry's trusted-app list to allow all callers (`applications: <null>`) ([`security(1)`][sec-man], [`SecAccessCreate`][secaccess])                                                                                                                                    | **High** — `security(1)` explicitly warns `(insecure, not recommended!)`. Any local same-user process (including malware) can read the secret if the keychain is unlocked **and** partition checks pass ([`gosnowflake#1847`][gosnowflake-1847]) | Trivial                                                                                                                                                                                                 | File-based keychain; note `partition_id` still blocks callers on macOS 10.12+                                         |
| **Trusting `/usr/bin/security` (`-T /usr/bin/security` + `apple-tool:`)**                           | Grants Apple's CLI tool silent read access so scripts/CLIs can fetch secrets via subprocess ([`security(1)`][sec-man], [OpenRadar #16303][openradar-16303])                                                                                                                                  | **High** — functionally similar to "Allow all applications" for any same-user process that can exec `/usr/bin/security`; directly exploited by macOS infostealers ([MITRE T1555.003][mitre-t1555-003], [Trellix][trellix])                       | Low                                                                                                                                                                                                     | macOS 10.12+ (`apple-tool:` required alongside `-T` for `security`)                                                   |
| **`security` CLI inspection (read-only)**                                                           | `security dump-keychain -a` (never `-d`) and `find-generic-password` without `-w`/`-g` inspect ACL entries, trusted paths, and `partition_id` without printing secret material ([`security(1)`][sec-man])                                                                                    | **Minimal** — metadata-only; note `security` is a user CLI, not a stable API ([ADF #857304][adf-857304])                                                                                                                                         | Low                                                                                                                                                                                                     | macOS 10.12+ for `partition_id` output; format may change                                                             |
| **`security` CLI in-place partition repair**                                                        | `set-generic-password-partition-list -S ...` updates only the partition list using the login keychain password, ideally fed via `security -i` stdin rather than `-k` on `argv` ([`security(1)`][sec-man])                                                                                    | **Medium** — avoids deleting/recreating the secret, but requires the user's keychain password interactively; passing `-k` on `argv` leaks the password to `ps`/process logs (flagged deprecated in [`security(1)`][sec-man])                     | Medium                                                                                                                                                                                                  | macOS 10.12+                                                                                                          |
| **Post-update LaunchAgent / hook detecting DR drift + user-approved migration**                     | Periodically compares `codesign -d -r-` and `dump-keychain -a` metadata against a saved baseline (no secrets); on mismatch, alerts the user and offers an interactive, explicitly approved repair                                                                                            | **Low** — preserves human consent before any ACL change; avoids silent broadening or automated clicking. Never runs writes unattended                                                                                                            | Medium                                                                                                                                                                                                  | All modern macOS; LaunchAgents run in user context                                                                    |
| **Delete-and-recreate fallback**                                                                    | Reads secret, snapshots ACL metadata (0600, no secret), deletes item, re-adds with updated `-T` list and `partition_id`, rolls back on error (recommended via `security -i` stdin, `-X <hex>` for binary data)                                                                               | **Medium–High** — temporary loss window if killed mid-rewrite; requires holding secret in memory; must skip delete on snapshot failure, arg overflow, or locked keychain ([`security(1)`][sec-man], [ADF delete pitfall][adf-sec-delete])        | High (to make safe for binary secrets, signals, rollback)                                                                                                                                               | File-based keychain; fragile with `security -i` arg cap                                                               |
| **Self-signed local identity wrapper / re-sign**                                                    | Signs a locally built ad-hoc CLI (never vendor `.app`s!) with a self-signed Code Signing cert ([Code Signing Guide][cs-guide-proc])                                                                                                                                                          | **Medium** — satisfies gate 1 DR across rebuilds, **but** fails Apple PKI trust, cannot be notarized ([Notarization][notarization]), and gets a `cdhash:` partition on gate 2 (`frdminc/aiuse#30` pass 3)                                        | Medium                                                                                                                                                                                                  | macOS 10.12+ (partition caveat applies)                                                                               |
| **Apple-issued stable-identity helper** (Apple Development or Developer ID + bundle + access group) | Dedicated helper binary/bundle signed with an Apple-issued cert; for **data protection keychain**, uses `keychain-access-groups` entitlement authorized by a provisioning profile in an app-like bundle ([TN3137][tn3137], [Keychain Sharing][kc-sharing], [Daemon Signing][daemon-signing]) | **Lowest** — strong Team ID isolation, `teamid:` partition stability, Hardened Runtime + notarization compatibility (Developer ID), optional biometrics/Secure Enclave ([TN3137][tn3137], [Platform Security][platform-sec])                     | High — requires Apple Developer membership, bundle wrapper, provisioning profile; **cannot** reach legacy file-based items via access groups; **cannot** run from `launchd` daemons (user context only) | macOS 10.9+ (all classes sync macOS 11+); `security` CLI does **not** manage data protection items ([TN3137][tn3137]) |

### Key trade-offs

#### Least privilege and malware exposure

- **"Allow all applications" (`-A`) and trusting `/usr/bin/security` erase the
  per-app boundary.** Even while a user session is unlocked, the file-based
  keychain normally restricts which binaries can decrypt an item's secret value
  ([Eclectic Light][el-explainer]). Adding `-A` (with matching partition) or
  adding `/usr/bin/security` to an item's ACL removes that barrier for any
  process running as the same user.
- **Real-world infostealers target `security` directly.** MITRE ATT&CK
  [T1555.003][mitre-t1555-003] and incident analyses from
  [Trellix][trellix] and [Huntress (MacSync Stealer)][huntress-macsync] document
  macOS malware invoking `security find-generic-password` and
  `security dump-keychain`—and even displaying forged password prompts with
  Apple's padlock icon to capture the login password and run
  `security unlock-keychain` offline. Keeping secrets off broad ACLs raises the
  cost against opportunistic same-user scripts that have not phished the
  login password (though once an attacker captures the login password itself,
  they can unlock and decrypt a file-based keychain directly).
- **Process-argument exposure (`argv`).** Passing `-w <secret>` or
  `-k <password>` directly as CLI arguments exposes them to process listings and
  shell history; [`security(1)`][sec-man] marks `-k password` deprecated and
  advises omitting the value of `-w` to prompt, or feeding commands over stdin
  with `security -i` (noting `security -i` enforces a per-line argument cap, so
  commands must be checked before deleting an item). Note also that
  `find-generic-password -w` prints raw hex for non-printable/binary values,
  whereas `-g` distinguishes `"text"` from `0x<HEX>` so binary items can be
  re-added byte-for-byte with `-X <hex>` (`frdminc/aiuse#30` comment).

#### Notarization, Hardened Runtime, and re-signing vendor apps

- **Never re-sign third-party Developer ID apps.** Any post-signing edit
  invalidates the vendor's code signature ([Code Signing Guide][cs-guide-proc])
  and breaks notarization/ticket validity ([Notarization][notarization]),
  causing Gatekeeper rejections, broken auto-updaters, and invalidation of
  other TCC/privacy grants that track the vendor's DR ([TN3127][tn3127]).
- **Self-signed certs are strictly local.** Apple's
  [Code Signing Tasks][cs-guide-proc] warns never to ship self-signed binaries;
  they cannot enable [Hardened Runtime][hardened-runtime] notarization, which
  requires a Developer ID certificate and secure timestamp
  ([Notarization][notarization]).
- **Developer ID intermediate expiry awareness.** The original Developer ID
  Certification Authority (Sub-CA) expires on February 1, 2027; Apple requires
  signing new releases and `.pkg` installers with certificates issued by the
  Developer ID Certification Authority (G2) and including a secure timestamp
  (previously signed, notarized, securely timestamped Mac apps continue to work;
  see [Apple Developer News: Sub-CA expiry][dev-id-subca],
  [Replacing Developer ID certificates][dev-id-replace], and
  [TN3161][tn3161]).
- **Modern runtime constraints (macOS 14+).** Apple's
  [launch environment and library constraints][launch-constraints] complement
  DRs by limiting which libraries or parent processes can run a signed binary,
  reducing dylib-hijacking risk against trusted helpers.

#### macOS version differences

| macOS version        | Notable Keychain / signing change                                                                                                                                                                                 | Source                                                                     |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| **10.9 Mavericks**   | Introduced the data protection keychain on macOS for iCloud Keychain (password classes)                                                                                                                           | [TN3137][tn3137]                                                           |
| **10.11 El Capitan** | Formally deprecated legacy `SecKeychain` APIs (though still present for compatibility)                                                                                                                            | [Eclectic Light history][el-history]                                       |
| **10.12 Sierra**     | Added the `partition_id` second-layer ACL gate (`apple:`, `apple-tool:`, `teamid:`, `cdhash:`) and `set-*-partition-list` subcommands                                                                             | [OpenRadar #16303][openradar-16303], [`security(1)`][sec-man]              |
| **10.15 Catalina**   | Required notarization (Developer ID + Hardened Runtime + secure timestamp) for software distributed outside the App Store                                                                                         | [Notarization][notarization]                                               |
| **11 (2020)**        | Data protection keychain synchronizes all item classes (not only passwords)                                                                                                                                       | [TN3137][tn3137]                                                           |
| **12 Monterey**      | `SecKeychainCreate` deprecated in the macOS 12 SDK                                                                                                                                                                | [TN3137][tn3137]                                                           |
| **14 Sonoma**        | Added launch environment and library constraints embedded in code signatures                                                                                                                                      | [TN3127][tn3127], [Launch Constraints][launch-constraints]                 |
| **15 Sequoia**       | Added standalone **Passwords** app (data protection keychain only); moved **Keychain Access** to `/System/Library/CoreServices/Applications/Keychain Access.app`                                                  | [Eclectic Light Sequoia][el-sequoia], [Eclectic Light history][el-history] |
| **26.4+**            | File-based keychains may require a SIP-protected entropy file in `/var/db/SystemKeys` (referenced via `salt` in `security show-keychain-info -s`), so a raw `.keychain-db` copy may not be standalone across Macs | [TN3137][tn3137], [Eclectic Light explainer][el-explainer]                 |

---

## 3. Defensive operator verification checks before approving a prompt

Before clicking **Allow** or **Always Allow**—and **especially** before entering
your login keychain password—run read-only checks to confirm both the requesting
binary and the keychain item's state. None of these commands print secret
values, and none bypass or suppress prompts.

### 3.1 Confirm the prompt is authentic (anti-phishing)

- Real Keychain authorization dialogs are presented by macOS (`SecurityAgent`),
  not by an app script (`osascript`), and explicitly offer **Deny**, **Allow**,
  and **Always Allow** (or explain why the keychain is locked).
- Be skeptical of repeated generic password dialogs asking only for your login
  password with no specific app/item context, especially right after running a
  copied terminal snippet or browser download—macOS stealers imitate Apple's
  padlock icon and validate guesses via `dscl . authonly`
  ([Huntress MacSync analysis][huntress-macsync]). If unsure, click **Deny** and
  inspect running processes first.

### 3.2 Inspect the requesting binary (read-only)

Replace `/Applications/<App>.app` (or `/path/to/<tool>`) with the exact binary
named in the prompt (resolve symlinks first with `realpath`):

```bash
# 1) Full signing metadata (TeamIdentifier, Authority chain, Identifier, flags)
#    Look for: Authority=Developer ID Application: ..., flags=...(runtime),
#    and verify TeamIdentifier is not "not set" and flags do NOT contain "adhoc".
codesign -dv --verbose=4 "/Applications/<App>.app"

# 2) Print the Designated Requirement (DR) stored in the signature
codesign -d -r- "/Applications/<App>.app"

# 3) Strictly verify bundle integrity and nested code
codesign --verify --deep --strict --verbose=2 "/Applications/<App>.app"

# 4) Check Gatekeeper assessment and notarization status
spctl --assess --type execute --verbose=4 "/Applications/<App>.app"
xcrun stapler validate "/Applications/<App>.app"

# 5) Inspect entitlements (check for unexpected debug/injection exceptions)
codesign -d --entitlements - "/Applications/<App>.app"
```

References: [TN3127][tn3127], [Code Signing Tasks][cs-guide-proc],
[Notarization][notarization], [Hardened Runtime][hardened-runtime].

To check whether a newly updated version (`<New>.app`) satisfies a previous
version's DR (`<Old>.app`), follow [TN3127's mutual-compatibility check][tn3127]:

```bash
codesign -d -r /tmp/old.req.txt "/path/to/<Old>.app"
sed -e 's/^designated => //' -i '' /tmp/old.req.txt
codesign --verify -vv -R /tmp/old.req.txt "/path/to/<New>.app"
rm -f /tmp/old.req.txt
```

If that check fails, the two builds do **not** share a compatible code
identity (for example, channel switch between Developer ID and Apple
Development, identifier rename, or ad-hoc rebuild).

### 3.3 Inspect the keychain item metadata without printing secrets

```bash
# Confirm the keychain itself exists and inspect lock/entropy settings (macOS 26.4+: -s)
security show-keychain-info -s ~/Library/Keychains/login.keychain-db

# Inspect metadata ONLY (NO -w and NO -g flags!) for a specific item
security find-generic-password -s "<service-name>" -a "<account-name>" \
  ~/Library/Keychains/login.keychain-db

# Inspect ACL entries and partition_id list (use -a ONLY; NEVER pass -d!)
# Filter locally to the target service name so you do not inspect unrelated items.
security dump-keychain -a ~/Library/Keychains/login.keychain-db \
  | grep -B 5 -A 45 '"svce"<blob>="<service-name>"'
```

What to look for in the `dump-keychain -a` output ([`security(1)`][sec-man],
[ADF #856050][adf-856050], [`gosnowflake#1847`][gosnowflake-1847]):

- `applications: <null>` on the `decrypt` entry → **"Allow all applications"**
  (overly broad; verify whether intentional).
- `/usr/bin/security` listed under `applications:` → any same-user process can
  read this item silently via `/usr/bin/security`.
- `requirement: cdhash H"..."` or `partition_id ... description: cdhash:...` →
  pinned to a single build; will break on the next update or rebuild.
- `partition_id` missing `teamid:<TEAM_ID>` (or `apple-tool:` if the app itself
  shells out to `/usr/bin/security`) → explains why clicking "Always Allow" in
  the password prompt fails to stop repeats.
- Stale or versioned binary paths (e.g., an old Caskroom version path) →
  compare against `realpath` of the currently installed executable.

### 3.4 Documented Apple behavior vs. app-specific hypotheses

When triaging a prompt, keep **proven platform rules** separate from
**unverified hypotheses** about any given vendor app:

| Category                                                    | Statement                                                                                                                                                                               | Status                                                                                                                                 |
| ----------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| **Documented Apple behavior**                               | File-based keychain ACLs check the caller's DR, not path alone; unsigned/ad-hoc code has no stable DR; Apple Development, Developer ID, and Mac App Store DRs differ unless customized. | Documented ([TN3127][tn3127], [TN2206][tn2206])                                                                                        |
| **Documented Apple behavior**                               | Data protection keychain uses `keychain-access-groups` + provisioning profiles in user context only; `security` CLI targets file-based keychains.                                       | Documented ([TN3137][tn3137], [Keychain Sharing][kc-sharing])                                                                          |
| **Documented Apple behavior**                               | No supported public API modifies `partition_id` or fully enumerates `SecTrustedApplication` code requirements; `security` is a user CLI, not an API.                                    | Apple DTS ([ADF #857304][adf-857304], [ADF #846505][adf-846505])                                                                       |
| **Documented / OSS-observed**                               | `partitionIdForProcess` assigns `cdhash:` to non-Apple-issued signers (including self-signed certs) and `teamid:<OU>` to Apple-issued certs.                                            | Observed in Darwin `securityd` ([`clientid.cpp`][clientid-cpp]) & testing (`frdminc/aiuse#30` pass 3); **not** public API contract     |
| **App-specific hypothesis (must verify per app & version)** | "This app re-prompts on update because it switched from Developer ID to an ad-hoc/local build or changed bundle ID."                                                                    | Verify with `codesign -dv --verbose=4` and `codesign -d -r-` on the installed binary                                                   |
| **App-specific hypothesis (must verify per app & version)** | "This app deletes and recreates its item instead of calling `SecItemUpdate`, dropping `partition_id` or helper ACL entries."                                                            | Verify by comparing `cdat`/`mdat` timestamps and `dump-keychain -a` before and after a token refresh or workspace open (metadata only) |
| **App-specific hypothesis (must verify per app & version)** | "This app's embedded CLI helper or updater was omitted from the item's ACL."                                                                                                            | Verify the helper's signing identifier vs. the `applications:` list in `dump-keychain -a`                                              |

### 3.5 Rollback and recovery for damaged or broadened ACLs

If an item's ACL was accidentally set to "Allow all applications," granted to
`/usr/bin/security`, or broken during a manual edit:

1. **Tighten in Keychain Access (GUI)** (`/System/Library/CoreServices/Applications/Keychain Access.app`
   on macOS 15+, `/Applications/Utilities/Keychain Access.app` earlier):
   open the item → **Access Control** → choose **Confirm before allowing access**
   and add only the verified real executable path(s). Avoid "Allow all
   applications to access this item."
2. **If `partition_id` was left wrong or emptied**, reset it interactively
   (omit `-k` so `security` prompts without placing your password in `argv` or
   shell history):
   ```bash
   security set-generic-password-partition-list \
     -S "teamid:<TEAM_ID>" \
     -s "<service-name>" -a "<account-name>" \
     ~/Library/Keychains/login.keychain-db
   ```
   (Only include `apple-tool:` if the verified app intentionally reads the item
   via `/usr/bin/security` and you accept the same-user exposure trade-off.)
3. **If a delete-and-recreate failed mid-way**, re-create the item using the
   saved metadata-only ACL snapshot (paths, label, service, account, partition
   list) and re-authenticate with the upstream provider to populate a fresh
   credential—never store plaintext backup secrets in repo files or logs.
4. **If a credential may have been exposed** (for example, after accidentally
   leaving an item wide open on an untrusted host or hitting a suspicious
   prompt), revoke/rotate the token at the provider first before tightening ACLs.

---

## 4. Comparison with current `aiuse` helpers (`main`)

On `main` (commit `1446fca`), [`src/aiuse/macos_trust.py`](../src/aiuse/macos_trust.py)
provides `aiuse trust` with `status`, `setup`, `sign-caut`, `grant-guide`,
`probe`, and `fix-codexbar-cache`. Compared against the findings above:

| Area                                  | Current `main` behavior                                                                                      | Gap vs. researched pattern                                                                                                                                                                                                                                                                  |
| ------------------------------------- | ------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Default signing identity**          | Self-signed local cert (`DEFAULT_CODESIGN_IDENTITY`)                                                         | Survives DR check (gate 1) only; `securityd` analysis indicates self-signed code gets a `cdhash:` partition (gate 2), so rebuilds still break partition checks. Preferring an existing Apple Development or Developer ID identity (when available) would yield a stable `teamid:` partition |
| **Repair secret transport**           | `fix_codexbar_cache_account()` passes `-w <secret>` and optional `-k <keychain_password>` directly on `argv` | Exposes secret and keychain password to process listings; `security -i` via stdin keeps values off `argv` (subject to `security -i` line-argument cap and `-X <hex>` for binary secrets)                                                                                                    |
| **Trusted apps added by repair**      | Adds the app, its CLI helper, **and** `/usr/bin/security`                                                    | Trusting `/usr/bin/security` broadens access to any same-user process; only include it where a caller genuinely requires CLI reads and document the exposure                                                                                                                                |
| **Snapshot and rollback**             | Deletes then re-adds without saving ACL metadata first                                                       | A failed `add` or mid-flight kill risks losing the item; save a `0600` metadata-only snapshot (no secret) before any delete and refuse to delete without a verified rollback path                                                                                                           |
| **Read-only audit & drift detection** | `status` checks `codesign` and lists item accounts                                                           | No read-only ACL/`partition_id` audit flagging `cdhash:` pins, `-A` (`applications: <null>`), `/usr/bin/security` trust, stale paths, or DR changes since baseline                                                                                                                          |
| **Locked vs. missing classification** | Errors summarized generically in repair output                                                               | Distinguishing locked/interaction-not-allowed from missing prevents destructive fallback resets                                                                                                                                                                                             |

> Note: Follow-up branches referenced in [`frdminc/aiuse#30`][aiuse-30]
> prototype several of these improvements (exit-code classification, `security -i`
> stdin transport, ACL snapshot/rollback, `trust audit`, binary `-X` handling,
> signal deferral). Those changes are not yet merged on `main` (`1446fca`).

---

## 5. Recommended approach

**Enhance `aiuse trust` incrementally rather than replacing it** with a custom
data-protection-keychain wrapper daemon:

1. **Do not adopt a custom data-protection-keychain helper for `aiuse`'s CLI
   right now.** A data protection keychain helper requires an app-like bundle,
   an Apple-issued signing identity, and a provisioning profile, only works in a
   user login context (not system `launchd` daemons), and still cannot read
   existing third-party file-based keychain items ([TN3137][tn3137]).
2. **Keep `aiuse trust` focused on read-only verification + user-approved
   repair:**
   - Default to read-only inspection (`codesign -dv`, `codesign -d -r-`,
     `security dump-keychain -a` without `-d`, `find-generic-password` without
     `-w`/`-g`).
   - Prefer an Apple-issued identity (Developer ID or Apple Development) over a
     self-signed certificate when signing locally compiled CLIs that need
     partition-list stability across rebuilds; flag self-signed identities in
     status/audit output as DR-stable but partition-fragile.
   - Surface DR/ACL/partition drift after updates (e.g., via `aiuse doctor` or
     an optional read-only LaunchAgent notifier) and require explicit
     interactive operator approval before modifying any ACL or partition list.
   - Route any unavoidable delete-and-recreate repair through `security -i` on
     stdin (never `-w`/`-k` on `argv`), handle binary secrets via `-g` + `-X`,
     enforce `security -i`'s argument limit before deleting, save a `0600`
     metadata-only snapshot with rollback, and never delete on
     locked/interaction-not-allowed errors.
   - Prefer in-place `set-generic-password-partition-list` (without `-k` on
     `argv`) over delete-and-recreate whenever only `partition_id` drifted.
   - Keep "Allow all applications" prohibited as a default, minimize trusting
     `/usr/bin/security`, and never re-sign vendor-shipped `.app` bundles.

---

## 6. Open questions and facts needing vendor / on-screen confirmation

1. **Installed build provenance for affected vendor apps (e.g., OpenUsage in
   [`frdminc/aiuse#30`][aiuse-30]):** Confirm on the target Mac whether the
   installed bundle is the notarized Developer ID release or a local ad-hoc dev
   build (different bundle identifier / `cdhash` DR), and whether its updater
   preserves signing identifier and Team ID across version bumps.
2. **Vendor keychain write path:** Confirm with upstream app maintainers
   whether token/cache updates call `SecItemUpdate` (preserving ACL and
   `partition_id`) or `SecItemDelete` + `SecItemAdd` (resetting them, as
   reported in [`claude-code#62213`][cc-62213] and
   [`CodexBar#679`][codexbar-679]), and whether apps intend to migrate to the
   data protection keychain.
3. **Self-signed `partition_id` behavior on current macOS releases:** Confirm
   interactively on the operator's macOS version (including macOS 26.4+ if
   applicable) that re-signing a test binary with a local self-signed cert
   triggers a `cdhash:` partition miss on rebuild while an Apple Development
   cert yields a stable `teamid:` partition.
4. **Live login-keychain audit & drift baseline:** No real login-keychain item
   ACL was modified or inspected with `-w` during this research. An operator
   must run the read-only audit commands interactively on the target Mac to
   record which items already trust `/usr/bin/security`, `-A`, or stale paths.
5. **macOS 26.4+ file-based keychain changes:** Verify whether the protected
   entropy file model ([TN3137][tn3137]) changes any `security -i` or
   `set-generic-password-partition-list` behavior on macOS 26.4+ compared to
   earlier releases.
6. **G2 Developer ID certificate transitions:** Confirm whether upcoming vendor
   re-signs from the expiring original Developer ID intermediate to G2 keep the
   exact same Team ID (`subject.OU`) and DR compatibility (OID
   `1.2.840.113635.100.6.2.6` matches both intermediates, but confirm on real
   releases once shipped).

---

## References

- [Apple TN3127: Inside Code Signing: Requirements][tn3127]
- [Apple TN3126: Inside Code Signing: Hashes][tn3126]
- [Apple TN3137: On Mac keychain APIs and implementations][tn3137]
- [Apple TN3161: Inside Code Signing: Certificates][tn3161]
- [Apple TN2206: macOS Code Signing In Depth][tn2206]
- [Apple Code Signing Tasks (Archive)][cs-guide-proc]
- [Apple Code Signing Requirement Language (Archive)][cs-guide-req]
- [Apple `SecAccessCreate(_:_:_:)`][secaccess]
- [Apple `SecTrustedApplicationCreateFromPath(_:_:)`][sectrusted]
- [Apple `SecItemUpdate(_:_:)`][secitemupdate]
- [Apple `SecItemDelete(_:)`][secitemdelete]
- [Apple Sharing access to keychain items among a collection of apps][kc-sharing]
- [Apple Keychain Access Groups Entitlement][kc-entitlement]
- [Apple Signing a daemon with a restricted entitlement][daemon-signing]
- [Apple Notarizing macOS software before distribution][notarization]
- [Apple Hardened Runtime][hardened-runtime]
- [Apple Developer News: Developer ID Sub-CA expiry (Feb 1, 2027)][dev-id-subca]
- [Apple Help: Replacing Developer ID certificates][dev-id-replace]
- [Apple Applying launch environment and library constraints][launch-constraints]
- [Apple Platform Security: Keychain data protection][platform-sec]
- [`security(1)` manual page (Xcode man pages mirror)][sec-man]
- [Apple Developer Forums #856050: ad-hoc DR and `partition_id` `cdhash`][adf-856050]
- [Apple Developer Forums #857304: no supported API for modifying partition lists][adf-857304]
- [Apple Developer Forums #846505: limits of public ACL inspection APIs][adf-846505]
- [Apple OSS mirror: `securityd/src/clientid.cpp`][clientid-cpp]
- [OpenRadar #16303: macOS 10.12 Sierra partition list introduction][openradar-16303]
- [The Eclectic Light Company: Explainer: Keychains (macOS 26.4 entropy files)][el-explainer]
- [The Eclectic Light Company: A brief history of keychains][el-history]
- [The Eclectic Light Company: Inside Sequoia's new Passwords app][el-sequoia]
- [MITRE ATT&CK T1555.003: Credentials from Web Browsers][mitre-t1555-003]
- [Trellix: MacOS Malware Surges as Corporate Usage Grows][trellix]
- [Huntress: Reverse Engineering the Six Stages of MacSync Stealer and RAT][huntress-macsync]
- [`snowflakedb/gosnowflake#1847`: `-A` does not bypass `partition_id`][gosnowflake-1847]
- [`anthropics/claude-code#81707`: partition-list mismatch vs. Always Allow][cc-81707]
- [`anthropics/claude-code#62213`: delete+add dropping `apple-tool:`][cc-62213]
- [`anthropics/claude-code#62361`: recurring `partition_id` reset][cc-62361]
- [`docker/sbx-releases#783`: versioned Caskroom path in Keychain ACL][sbx-783]
- [`steipete/CodexBar#679`: app vs. embedded CLI ACL mismatch][codexbar-679]
- [`frdminc/aiuse#30`: source research issue][aiuse-30]

[tn3127]: https://developer.apple.com/documentation/technotes/tn3127-inside-code-signing-requirements
[tn3126]: https://developer.apple.com/documentation/technotes/tn3126-inside-code-signing-hashes
[tn3137]: https://developer.apple.com/documentation/technotes/tn3137-on-mac-keychains
[tn3161]: https://developer.apple.com/documentation/technotes/tn3161-inside-code-signing-certificates
[tn2206]: https://developer.apple.com/library/archive/technotes/tn2206/_index.html
[cs-guide-proc]: https://developer.apple.com/library/archive/documentation/Security/Conceptual/CodeSigningGuide/Procedures/Procedures.html
[cs-guide-req]: https://developer.apple.com/library/archive/documentation/Security/Conceptual/CodeSigningGuide/RequirementLang/RequirementLang.html
[secaccess]: https://developer.apple.com/documentation/security/secaccesscreate(_:_:_:)
[sectrusted]: https://developer.apple.com/documentation/security/sectrustedapplicationcreatefrompath(_:_:)
[secitemupdate]: https://developer.apple.com/documentation/security/secitemupdate(_:_:)
[secitemdelete]: https://developer.apple.com/documentation/security/secitemdelete(_:)
[kc-sharing]: https://developer.apple.com/documentation/security/sharing-access-to-keychain-items-among-a-collection-of-apps
[kc-entitlement]: https://developer.apple.com/documentation/bundleresources/entitlements/keychain-access-groups
[daemon-signing]: https://developer.apple.com/documentation/xcode/signing-a-daemon-with-a-restricted-entitlement
[notarization]: https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution
[hardened-runtime]: https://developer.apple.com/documentation/security/hardened-runtime
[dev-id-subca]: https://developer.apple.com/news/?id=w4atic4c
[dev-id-replace]: https://developer.apple.com/help/account/certificates/replace-developer-id-certificates
[launch-constraints]: https://developer.apple.com/documentation/security/applying-launch-environment-and-library-constraints
[platform-sec]: https://support.apple.com/guide/security/keychain-data-protection-secb0694df1a/web
[sec-man]: https://keith.github.io/xcode-man-pages/security.1.html
[adf-856050]: https://developer.apple.com/forums/thread/856050
[adf-857304]: https://developer.apple.com/forums/thread/857304
[adf-846505]: https://developer.apple.com/forums/thread/846505
[adf-sec-delete]: https://developer.apple.com/forums/tags/security?page=3
[clientid-cpp]: https://github.com/Apple-FOSS-Mirror/Security/blob/master/securityd/src/clientid.cpp
[openradar-16303]: https://github.com/lionheart/openradar-mirror/issues/16303
[el-explainer]: https://eclecticlight.co/2026/10/07/explainer-keychains/
[el-history]: https://eclecticlight.co/2025/03/01/a-brief-history-of-keychains/
[el-sequoia]: https://eclecticlight.co/2024/09/26/inside-sequioas-new-passwords-app/
[mitre-t1555-003]: https://attack.mitre.org/techniques/T1555/003/
[trellix]: https://www.trellix.com/blogs/research/macos-malware-surges-as-corporate-usage-grows/
[huntress-macsync]: https://www.huntress.com/blog/macsync-stealer-rat-reverse-engineering
[gosnowflake-1847]: https://github.com/snowflakedb/gosnowflake/issues/1847
[cc-81707]: https://github.com/anthropics/claude-code/issues/81707
[cc-62213]: https://github.com/anthropics/claude-code/issues/62213
[cc-62361]: https://github.com/anthropics/claude-code/issues/62361
[sbx-783]: https://github.com/docker/sbx-releases/issues/783
[codexbar-679]: https://github.com/steipete/CodexBar/issues/679
[aiuse-30]: https://github.com/frdminc/aiuse/issues/30
