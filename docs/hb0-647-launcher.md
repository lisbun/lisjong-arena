# HB0.2 launcher（#647、1つのsystemd serviceによる実行と受理）

[`scripts/hb0_647_launch.py`](../scripts/hb0_647_launch.py)は、[HB0 adapter](riichilab-hb0-feasibility.md)のHB0.2（選定10卓）を、1つのsystemd user serviceの中で1回だけ実行し、serviceの外から受理を判定する外側の監督です。標準libraryだけで書いています。

- 設計：#647の実行票[v1.2](https://github.com/lisbun/lisjong-arena/issues/647#issuecomment-7880830649)と、その[設計レビュー](https://github.com/lisbun/lisjong-arena/issues/647#issuecomment-7880866345)
- 承認：[第一承認](https://github.com/lisbun/lisjong-arena/issues/647#issuecomment-7881001139)は、実装と合成試験、merge後のデータなしの環境準備・`check`・`rehearse`までです。
- **実manifestを読む`start`（preflightと10卓run）は、v2実行票の独立レビューと第二承認の後に1回だけ行います。** それまではHOLDです。

## 構成

- **1つのservice**：launcher（`serve`）と、その子（identity probe、preflight、run）がすべて1つのtransient serviceのcgroupに入ります。最後の停止線はsystemd自身が持ちます。
  - CPU：`CPUQuota=100%`
  - memory・swap：`MemoryMax`と`MemorySwapMax=0`
  - 時間：`RuntimeMaxSec`と`TimeoutStopSec`
  - 回収：`KillMode=control-group`、`OOMPolicy=kill`
- **永続の書込み先は2つだけ**：serviceのstdoutとstderrのfileです。どちらもsystemdが開き、`LimitFSIZE`がsizeを抑えます。serviceは`ProtectSystem=strict`で、書込み可のpathを持ちません。runnerの出力は、tmpfsの`/srv`に書かれます。
- **frame**：launcherはstdoutに、frame付きの記録だけを書きます。
  - 形式：`HB02 <kind> <length> <sha256>\n<payload>\n`
  - 順序：begin → event* → preflight → runsum → run → launch
  - accept側は、全byteが完全なframeに属することと、この順序を照合します。
- **受理（accept）はserviceの外**：`start`は、`--remain-after-exit`でserviceを起動します。launcherが終わった後もunitは残るので、`start`はそのまま次の値を読みます（unitのGC対策）。serviceのcgroupは、終了と同時にsystemdが削除するので、証拠に使いません。
  - systemdの値：`Result`、終了status、timestamp、`CPUUsageNSec`、実効設定
  - 共有cap slice（`hb02-cap.slice`）の値：`memory.peak`、`memory.swap.peak`、`memory.events`（起動前との差分）、実効上限
  - serviceのcgroupが消えたこと（または空であること）
  - そのうえで、preflightとrunの出力を自分で検証し直し、launcherの判定と比べます。最後にunitを止め、`acceptance.json`を書きます。

## コマンド

どのコマンドもLinux（WSL2）専用です。`python -I -B`で、絶対pathから起動します。科学code（adapter）は、固定revision `075652f`をvenvにinstallします。launcherは、別の固定revisionのcheckoutにあるscriptを実行します。

| コマンド | すること | 読むもの・書くもの |
|---|---|---|
| `plan` | 環境を測り、正規化したplanをstdoutに出す | venvを読む。何も書かない |
| `check` | 環境identity、systemdの版とcontroller、電源、空き容量、unit名の未使用、plan（任意）を照合する | service・probe unitは起動しない。何も書かない。共有cap slice内で動き、その実効値を検証し、slice自身以外のhb02 unitが残っていればFAIL。時間・CPU（sliceの実測）を10分・5 CPU分の枠で判定する。原本dirは受け付けない |
| `rehearse` | 合成のprobe 10種を、本物のunitで順に実行する | `…/hb0-2/rehearsal/`（1回限り） |
| `start` | latch → service起動 → 待機 → 受理 → unit停止 | `…/hb0-2/launch/`（1回限り）。**第二承認の後だけ** |

例（値はv2実行票で固定します）：

```bash
L=$HOME/lisjong-runs/arena647
python -I -B $L/launcher/scripts/hb0_647_launch.py check \
  --python $L/venv/bin/python --native-wheel $L/wheel/<native wheel> \
  --launcher-revision <launcherのfull SHA>
python -I -B $L/launcher/scripts/hb0_647_launch.py rehearse \
  --python $L/venv/bin/python --native-wheel $L/wheel/<native wheel> \
  --launcher-revision <launcherのfull SHA>
```

- `rehearse`と`start`の前に、親dir（`$HOME/lisjong-runs/arena647/hb0-2`）を作り、権限を0700にしておきます。証拠dirは、その中にlauncherが排他的に作ります。
- dirが既にあれば、何も読まずに止まります。途中まで作られたdirも、使用済みとして扱います。dirを消して再実行することは、手順として禁止します。
- `start`はSIGINT・SIGTERM・SIGHUPを無視します。受理の途中で切られないようにするためです。中止するときは、`systemctl --user stop hb02-launch`でunitを止めます。その場合、受理はINVALIDになります。

## 上限（HB0.2本番の値。planに固定する）

| 項目 | 値 | 仕組み |
|---|---|---|
| serviceの実時間 | `RuntimeMaxSec=840`、`TimeoutStopSec=10`で、最悪850秒 | systemd |
| launcherの内部期限 | identity 90秒、preflight 120秒、run 600秒、readback 800秒、自己停止 820秒 | 起点は、launcherの最初の`CLOCK_MONOTONIC_RAW`。等号を含めて超過とする |
| CPU | serviceは`CPUQuota=100%`で、受理条件は`CPUUsageNSec`≦850秒。外側（start・accept）は自身と子の合計で≦10秒 | systemd、`RLIMIT_CPU`（15秒）、getrusage |
| memory | serviceは`MemoryMax=1920M`、外側は`RLIMIT_DATA` 64 MiB、各子は32 MiB（補助）。2 GiBの実効上限は共有cap slice（kernel）が課す | systemd、rlimit |
| swap | `MemorySwapMax=0`。`memory.swap.peak`=0を、service内で開始前に、cap sliceで開始前と受理時に確認する | systemd、cgroup |
| process | `TasksMax=32` | systemd |
| 外側の時間 | latchと起動まで30秒、serviceの終了から`acceptance.json`まで30秒 | 外側のRAW時計 |
| 永続disk | stdout・stderrが各48 MiB（`LimitFSIZE`）、latch・plan・acceptanceが各1 MiB以下。合計は約100 MiB（acceptance.done.jsonを含む。小fileの上限を実際に適用） | kernel、作成時の検査 |
| stdoutの通常記録 | 40 MiBまで。残り8 MiBは停止記録用に空けておく | launcher |
| tmpfs | `/srv` 40 MiB、`/tmp` 16 MiB（memoryとして計上される） | systemd |
| run出力 | 16 MiB以下。adapterの上限64 MiBより厳しい。超えたらSTOP | launcher |
| byte予算 | runは`--run-byte-limit 25165824`（24 MiB）。preflightはadapterの16 MiB | adapter |
| network | `PrivateNetwork=yes`、`RestrictAddressFamilies=`（空の許可リスト＝全拒否） | systemd |
| 開始前 | AC電源、空き3 GiB以上、unitが未load | `start` |

- 全工程の合計は、設定の上ではwall 910秒以下（30＋850＋30）、CPU 860秒以下（850＋10）です。従来の1,800秒・900 CPU秒の内側に収まります。
- これは設定から計算した値で、実機での保証ではありません。実効性はrehearsalで確かめます。

## 判定

### launcher（`launch`記録）

計算順は、手続・資源・整合性を先に、coverageを後にします（実行票v1.1 B1）。

1. 手続・資源・整合性
   - planのdigest
   - launcherのSHA-256とpath
   - 自分のcgroupで、limitが開始前に効いていること
   - networkが`lo`だけであること
   - 環境identity：RECORDのhash、VCSのcommit、adapterのgit blob、native wheel、Python・native・runnerのprobe
2. preflight
   - 条件：exit 0、`PREFLIGHT_PASS`、identity、選定digest（prefix10）、eligible 174、planned 10、`regular_size_match`=10
   - preflightが通るまで、runを起動しません。
3. run
   - summary・出力のSHA-256、schemaのallowlistを照合します。
   - 進捗10/10/10/0、`audit`と集計の分母、S-P・S-H1の100%、S-H2の各和、待ち形の行数を照合します。
4. coverageの判定
   - 整数比較`20×exact ≥ 19×all`を、全体と観測席4つそれぞれに適用します。
   - ある席のDが0、または95%未満（理由は既知のものだけ）ならHOLDです。
   - 未知の理由・不一致・期限超過・上限到達は、すべてSTOPです。

### 受理（`acceptance.json`）

受理の条件は、次のすべてです。

- systemdの値
  - `Result=success`、`ExecMainCode=1`、`ExecMainStatus=0`、`NRestarts=0`
  - 主processの実行時間が820秒以下、activation以後で850秒以下
  - `CPUUsageNSec`が850秒以下
  - 実効設定が期待値と一致
- cgroupの値
  - serviceのcgroupが消えている、または残processが0
  - cap sliceの`memory.events`（配下の全cgroupを含む）のmax・oom・oom_kill・oom_group_killが、起動前からすべて増えていない。読めない、または減った場合は不明としてINVALID
  - cap sliceの`memory.peak`が2 GiB以下、`memory.swap.peak`が0、limitの値が期待どおり
  - service自身のlimitは、入力を読む前にservice内で照合した記録（`limits_live_before_input`）と、`systemctl show`の実効設定で確かめる
- 証拠file：dirの中身が4 fileだけで、stdout・stderrが上限以下
- 外側：時間・CPU・memory・時計
- 記録の照合
  - beginとlaunchのplan digestとInvocationIDが、systemdの値と一致する
  - frameのhashが一致する
  - **acceptが独立に再検証したpreflightとrunの判定・coverageが、launchの記録と一致する**

判定の値は次の3つです。

- `ACCEPTED`：launchがPASS
- `HOLD`：launchがHOLD
- `INVALID`：上のどれかを満たさない

`acceptance.json`が無い、書きかけ、または期限後のものは採用しません。latchの後に`start`自身が失敗した場合も、unitを止めたうえで、INVALIDの`acceptance.json`を書きます。

## rehearsalのprobe（合成・データなし）

| probe | 内容 | 期待 |
|---|---|---|
| normal | 合成のpreflightとrun（実runnerと同じschema） | ACCEPTED |
| hold | 1席だけS-H2が95%未満 | HOLD（seat 2） |
| preflight_stop | preflightがSTOP | INVALID、runは未起動 |
| late_deadline | readbackの期限を3秒にし、runを4秒にする | INVALID（`readback_deadline`） |
| late_exit | PASSを記録した後、自己停止の期限を過ぎてから終了する | INVALID（`main_runtime_over_limit`） |
| runtime_timeout | 子が無限ループし、`RuntimeMaxSec=20（専用fixture）`で止まる | INVALID、`Result=timeout`、残process 0 |
| launcher_kill | launcherが自分をSIGKILLし、setsidした孫が残る状況にする | INVALID、`Result=signal`、残process 0 |
| oom | 子が`MemoryMax=256M`を超えて確保する | INVALID、`Result=oom-kill` |
| isolation | unitの中から能力を確かめる | ACCEPTEDで、すべての検査がtrue |
| stdout_fsize | launcherがstdoutを`LimitFSIZE`まで埋める | INVALID、stdoutのsizeが上限以下 |

isolationで確かめる項目：

- networkが`lo`だけ。AF_INET・AF_UNIXのsocketを作れない
- 書込みができない場所：証拠dir、その親、launcher dir、venv、HOME、`/mnt/c/Dev/lisjong-artifacts`
  - 書込みは試みず、mount flag（`statvfs`）だけを読む。一覧も取らない。原本とmanifestには触れない
- `/srv`と`/tmp`がtmpfsで、sizeが指定どおり。**成立し、空であると確かめた後にだけ**書込みを試す（不成立・非空なら、何も書かずにFAIL）。削除は、このprobeが作ったfileだけ
- 1 fileは`LimitFSIZE`で止まる（EFBIG）
- 複数fileの合計は、tmpfsのsizeで止まる（ENOSPC）

rehearsalの上限：全体でwall 600秒、CPU 300秒（第一承認の10分・5 CPU分）。probeごとに残りの予算を確かめ、足りなければFAILで止めます。

## 設計（v1.2）からの差と理由

- **`MemoryMax`は1920M**（v1.2では2G）：外側の`start`・acceptと合わせて2 GiBに収めるためです（設計レビューの「重なる場合も全体RAM2 GiB」）。
- **`--remain-after-exit`**：成功したtransient unitは、参照が無くなるとGCされます（設計レビューの注意）。終了後もunitを残し、同じ`start`の手順の中で、期限内に読みます（cgroupは残りません）。設計レビューの「同一のstart/accept手順から即時受理」に当たります。
  - 残processがあると、`populated`が0になりません。その場合は`RuntimeMaxSec`まで待った後、INVALIDになります。
- **acceptは`start`の後半**：別コマンドにすると、unitの保持と時間の管理が分かれるためです。
- **`runsum` frame**：runのstdoutの要約もframeに残し、acceptが独立に再検証できるようにしました。
- **HOLDもexit 0**：HOLDは正当な結果なので、systemdの終了証拠を残し、受理の値をHOLDにします。
- **`RestrictAddressFamilies=`（空）を追加**：socketを作れなくし、host socketの利用を能力として断ちます（設計レビューのR2「read-only mountはUNIX socket通信を禁止しない」）。
- **原本dirに`ReadOnlyPaths`を付けない**：`ProtectSystem=strict`で既に読み取り専用です。rehearsalに無いpropertyを本番だけに足さないためです。
- **`check`は原本dirを受け付けない**：第一承認の「check/rehearseに実manifest・原本を渡さない」に従います。

## 独立レビュー（#649）の指摘への対応（R2〜R5）

- **R2（受理の期限と証拠）**
  - 受理の最終のelapsed・CPU・RSSは、frame解析・検算・記録生成の後、さらに`acceptance.json`の書込み・fsyncの後にも取り直します。超過は`accept_over_time_final`などで判定が悪化し、さらに`acceptance.done.json`の書込み後にも取り直し、超過はINVALID（非0終了）です。採用条件は、done・そのdigest・`late=false`・launcherの終了status 0・最終期限内の完了がすべて揃うことです（`acceptance.json`やdone単独は成功の証拠にしません）。
  - `systemctl` / `systemd-run`の各呼出しは、残り時間と64 KiBの出力上限で縛ります。超過は子を殺してStopです。
  - `start_exit`が0でなければINVALIDです。
  - launch記録は受理側が独立に検査します：`kind`、全`checks`が真のbool、`watch.latched=null`、`elapsed_at_record`、未知keyなし。
- **R3（2 GiBとrehearsalの累計予算）**
  - 外側のheapを64 MiB、各`systemctl`子を32 MiB（`RLIMIT_DATA`、execの前に設定）に下げ、子は1つずつ実行します。`MemoryMax`1920 MiBと合わせて最大2016 MiBで、2 GiBに収まります。
  - 受理は実測のピーク（service peak + 外側RSS + 最大の子RSS）が2 GiB以下であることを確かめます。（#647 F2で廃止。共有cap sliceの`memory.peak`による判定に置き換えた。下記「合成rehearsalの実機結果への対応」を参照）
  - `check`も外側の制限の下で動きます。
  - `rehearse`は、環境測定から最終保存までの壁時計・累計CPU（service＋外側）・disk（root配下の実バイト）を各probeの前と最後に判定します。CPUカウンタが無いunitは上限で計上し、予算超過は全体FAILです。
- **R4（期待する失敗のfail-closed）**
  - `probe_expectation`は、各probe自身の原因（managerのresult、到達したphase、counter）、そのprobeに許す理由だけ、実在する回復（stop成功・inactive・残process 0。不明はFAIL）を要求します。
  - `runtime_timeout`は専用の20秒fixtureにし、`launcher_kill`は孫を含む3 process以上の観測を要求し、`stdout_fsize`はstdoutが上限に達したことを要求します。`isolation`は15項目すべての存在と真を要求します。
- **R5（読戻しschemaと環境identity）**
  - `results.strata`は固定の次元・status・葉（`rows` / `episodes` / `uuids`）だけを許します。疎な範囲は有効です。必須のmapは数値で代用できません。
  - UUIDはJSONをdecodeした後のkeyと文字列でも検査します。型は厳密に比べます（`False==0`、`10.0==10`を通さない）。
  - byte計上は`upper_bound_charged <= run_charged`と`max_game_charged <= run_charged`を要求します。
  - archive由来のwheelは、台帳（`VCS_WHEEL_LEDGER`、この版では空）に載らない限りidentity不明で拒否します。受け付けるのは、固定のrepository URLとcommitを持つVCS `direct_url`だけです。

## 差分再レビュー（#649 comment 7883945892）への対応

- **R3：2 GiBをkernelが強制する境界にする**
  - `check`・`rehearse`・`start`は、まず`hb02-cap.slice`の中で再実行します（`systemctl --user set-property --runtime`でsliceの上限を設定し、`systemd-run --user --scope --slice=hb02-cap.slice`で入り直す）。入ったかどうかは自分のcgroup pathで判定し、環境変数は信用しません。
  - sliceの上限は、`MemoryMax`2048 MiB・`MemorySwapMax=0`・`CPUQuota=100%`・`TasksMax=64`です。外側のprocess、各子、serviceの全体にkernelが課します。serviceの`MemoryMax`は1920 MiBのままなので、外側と子の合計は共有capの内側で数え、独立した128 MiBの追加予約ではありません。sliceは専用で他のworkloadを入れず、`systemctl --user set-property --runtime`で一時的に作り、user managerの再起動またはsliceの停止で消えます（OS設定は変更しません）。
  - 開始前に、`systemctl show`の値とsliceのcgroupファイル（memory.max・memory.swap.max・cpu.max・pids.max）が固定値と一致することを確かめます。受理では、sliceのpeakと上限をもう一度確かめます。unitは`--slice=hb02-cap.slice`で入り、systemdの`Slice`が一致しなければ`settings_mismatch`です。
  - identity測定の子（native import）もsliceの中で動き、時間（120秒）と出力（64 KiB）を縛ります。`RLIMIT_DATA`は補助として残し、上限の根拠にはしません。
  - これは、承認済みの「単一service」設計に、親の共有sliceを加える変更です。WSL・systemd 255で成立しなければ、`cap_slice_*`で止まり、runもrehearsalも始まりません（HOLD）。
- **R2：受理の証拠結合**
  - 開始時の`ControlGroup`・`InvocationID`を保持し、受理時に同一であることを要求します。取れなかった場合は不明として扱います。
  - latch・planは内容を再照合します。stderrは通常ファイルであることと、サイズ・sha256を、`O_NOFOLLOW`のchunk読みで確認します。
  - launch記録は、plan種別ごとの`checks`の厳密な集合、`watch`、時刻順のphase（全て`exit`0）、既知のeventだけを許します。serveは`preflight_passed`と`run_started`のphase eventを出します。
  - `acceptance.json`だけは成功の証拠ではありません。最終の測定は書込み後に取り、`acceptance.done.json`（受理ファイルのsha256、最終counter、late判定）が最後に書かれます。`start`は、done markerの判定を含む結果を返します。
- **R4：回収と固有原因**
  - 回収の証拠は、開始時に取ったcgroupだけです。不明（pathなし）はFAILで、正常・hold・isolationにも適用します。
  - `frames`はpreflightの内容を再検証し、run開始のphase eventを要求します。`oom`はcap sliceの`oom_kill`の差分を、`stdout_fsize`はstderrの固有marker（`stdout_fsize_efbig`）を要求します。
- **R5：語彙と型**
  - strataの各次元の値は、adapterの表（座席・巡目帯・待ち種別・立直状態など）で固定しました。必須mapは、実adapter出力と同じ形のキーと整数を要求します。
  - 選択・identity・audit・exit codeの比較は、型まで含めて厳密です。
- **rehearseの予算**：失敗unitのCPU欠損は、観測した壁時計＋stop・start猶予で計上します。最終保存の後に予算を取り直し、`rehearsal.done.json`にlate判定を残します。

## 未確認（rehearsalとv2で確認する）

- WSL・systemd 255での次の挙動
  - `RestrictAddressFamilies=`（空の許可リスト＝全拒否）
  - user manager下の`TemporaryFileSystem`
  - `LimitFSIZE`のEFBIG
  - `systemctl show`の出力形式
  - 失敗したunitの`CPUUsageNSec`
- 実データでの完走、提供率、時間、memory。rehearsalの性能は、実Pilotで完走することの証明ではありません。


## 再々レビュー（#649 comment 7886397134）への対応

- check: cap sliceの実効値をcheck/rehearse/startの全てで検証してから実行。`list-units`はslice自身だけを許可し、他のhb02 service/scope/sliceはFAIL。checkの壁時計とsliceのCPU実測を10分/5 CPU分の枠で判定する。rehearseも同じsliceのCPU実測を、自身の計数と比べて大きい方で課金する。
- 本番の最終受理: 回収確認（既知cgroupの消滅、または空）を本番にも必須にし、`acceptance.done.json`の書込み後に予算を取り直す。入力を読む前に、serviceがcap slice配下にあり、/srv・/tmpが所定のtmpfsであることを確認し、不成立ならSTOP。
- rehearsalの期待故障: killされたserviceが残してよいrecords理由は、終端record欠損・frame途中切断の2つだけ。beginはplanとInvocationIDに束縛し、他の理由は全てFAIL。
- readback: decision_sliceはadapterの固定表、teacher IDは245/357/358/552/non_teacherの固定集合。残っていた緩い数値比較（run_limit・audit・player_safe・hidden_counts・mechanism rows・launch coverage）を型厳密比較へ。
- 実機でのみ確認できる事項（sliceの階層・実効値・scopeの回収、64/32 MiBの実用性、20秒の十分性、WSL/systemd 255の機能）はrehearsalで確認し、不成立はFAIL/HOLD（無断の再試行・時間延長なし）。
## 最終残件（#649 comment 7886773503）への対応

- rehearsalの予算: probe開始前・最後・done保存後の全てで、自身＋service計数とsliceのCPU差分の大きい方を課金する。sliceの計数が欠損・減少した場合はFAIL。done保存後にも取り直し、超過は（doneがlate=falseでも）非0終了。外部終了statusも採用条件に含める。
- 実効wall停止線: check/rehearseは、`systemd-run --scope`に`RuntimeMaxSec=600`を付けて起動する（systemd自身が10分で止める。環境fingerprintも範囲内）。CPUの300秒は、probe開始前の残枠判定とsliceの実測による事後判定で閉じ、CPUQuota 100%により壁時計600秒がCPU 600秒を超えない上限になる。CPU 300秒の事前強制は行わない（事後INVALIDに留まる点を明記）。planの環境測定は`plan`コマンドで行い、第一承認の範囲外のため承認枠は第2承認で明示する。
- beginの束縛: 最初の完全なbegin frameだけを単独で検証し、plan・InvocationIDに束縛する。後続が解析できない（stdout_fsizeの充填など）場合も迂回しない。begin欠損・不正は`records:begin_invalid`。
- 九種九牌: `turn_ryukyoku`を固定語彙に追加（14値）。

## 合成rehearsalの実機結果（#647 comment 7912602611）への対応

- **F1：起動失敗の原因を残す。** `start`は、`systemd-run`のstdout・stderrを受理の`outer.start_stdout`・`outer.start_stderr`に残す。
  - 中身は、文字数、sha256、先頭4096文字、切捨ての有無。
  - 先頭の文字列では、home dirを`~`に置き換え、UUIDの形の文字列を`<uuid>`にする。受理を公開できる性質は保つ。
  - `systemd-run`自身が時間切れ・出力上限で止まった場合は、従来どおり`outer_error`になる。
- **F2：メモリの受入判定を、共有cap sliceの実測peakに集約する。**（ユーザー承認：#647 comment 7919171230）
  - 原因：Linuxの子の`ru_maxrss`は、fork時点の親のRSS最大値を引き継ぐ（execでも残る）。実機では、親（launcher）と子の値がbyte単位で一致した（rehearse 37,629,952、check 37,404,672）。親が32 MiBを超える限り、子のRSS 32 MiB判定は必ず不成立になる。最初の診断（identity probeの値が混入）は誤りで、PR #650の初版の`wait4`による子ごとの計測では解消しない（PR #650 comment 7913470965）。
  - 廃止した判定：子RSS 32 MiB（`outer_child_memory_over_limit`・`_final`）と、外側RSS・子RSS・service peakの合計による2 GiB判定（`tree_memory_over_2gib_or_unknown`・`_final`）。合計は同じページをfork/execで重ねて数え、実使用量を表さない。planの`outer.child_rss_limit`・`outer.memory_tree_limit`も削除した。
  - 子RSS（`children_max_rss_bytes`）は診断値として受理に記録し、判定には使わない。子ごとの計測機構（`wait4`など）は採用しない。
  - 置き換えた判定：受理時は従来どおり、cap sliceの実効値（memory.max 2 GiB・swap 0・cpu.max・pids.max）とその`memory.peak`が2 GiB以下で読めることを要求する（`cap_slice_*`）。最終counterにも、sliceの`memory.peak`（`outer.cap_slice_memory_peak`）を加え、`acceptance.json`の書込み後・done保存後に取り直す。読めないか2 GiBを超えれば`cap_slice_peak_over_or_unknown_final`でINVALID。
  - 維持する資源制御：共有slice（2 GiB、swap 0、CPUQuota 100%、TasksMax 64）、serviceの`MemoryMax`1920M、外側の`RLIMIT_DATA`64 MiB、各子の`RLIMIT_DATA`32 MiB、外側RSS 64 MiB（`outer_memory_over_limit`・`_final`）、serviceの実効値・所属・peak・OOM・swap・計測不明の判定。資源の強制境界は緩めていない。
  - `RLIMIT_DATA`はRSSの上限ではない（heap等のdata segmentの上限）。memoryの強制境界は、kernelが課すcap sliceの2 GiBとswap 0である。
  - rehearsalの期待条件：`oom`等のkillされるprobeに許す理由から、存在しなくなった`tree_memory_over_2gib_or_unknown`を除いた。要求する固有原因（sliceのsampleまたはcgroupのoom_kill等）は変えていない。
- 原因が分からない起動失敗そのものは、F1で証拠を得た後に扱う。今回の修正は、起動の成否を変えない。

## 合成rehearsal再試行の結果（#647 comment 7951207988）への対応

`systemd-run`が`Failed to set unit properties: Invalid argument`でunitを作れなかった。serviceに渡す全propertyと、`systemctl show`の期待値を、systemd v255の公開ソースと照合した（実機では動かしていない）。直したのは次の3件。

- **`RestrictAddressFamilies=none` → `RestrictAddressFamilies=`**：`none`はunitファイルの構文でだけ解釈される。`systemd-run -p`は`none`をfamily名として送り、managerがEINVALを返す。空の値は「空の許可リスト」になり、同じ全拒否になる。読戻し（`RestrictAddressFamilies`が空の値で表示されること）も受理条件に加えた。制限なしの場合は表示されないか`~`になるので、区別できる。
- **tmpfsの`/work` → `/srv`**：mount先は既存のディレクトリでなければならない。user managerは非特権のuser namespaceで動くので、`/`の下に`/work`を作れず、mountに失敗する。`/srv`は標準で存在する空のディレクトリで、tmpfsはserviceのmount namespaceの中だけで重なる。ホストの`/srv`は変わらない。無い環境では、mountに失敗して起動しない。
- **`ProtectHome=read-only`を追加**：`ProtectSystem=strict`は、`/home`・`/root`・`/run/user`を書込み可のまま残す。隔離検査の`home_read_only`・`evidence_parent_read_only`が成立せず、「書込み可のpathを持たない」という設計とも合わなかった。読戻しも受理条件に加えた。

次の点はソースだけでは確定できない。rehearsalで確認し、不成立ならFAILになる。

- WSLのkernelで、非特権のuser namespaceの中に新しいsysfsをmountできること（`network_only_lo`は`/sys/class/net`を読む）。cgroupが、その`/sys`の下に引き継がれること。
- `/mnt/c`（9p）が、読取り専用で再mountされること。systemdは、下位mountの再mountの失敗を無視する。`source_filesystem_read_only`が検査する。

## 合成rehearsal 3回目の結果（#647 comment 7952018524）への対応

最初のprobe（`normal`）で、service自体は成功した（launchはPASS、`Result=success`）。受理は`cgroup_unreadable`と`control_group_changed`でINVALIDになった。systemd v255は、unitが`exited`・`failed`になると空のcgroupを削除し、`ControlGroup`を空にする。「終了後もcgroupが残る」という受理の前提が誤っていた。

受理の証拠を、終了後も残るものに置き換えた（ユーザー承認：#647 comment 7952072740）。上限値と停止線、「不明はINVALID」は変えていない。

| 確認すること | 以前（終了後のservice cgroup） | 現在 |
|---|---|---|
| OOM・上限到達 | `memory.events` | cap sliceの`memory.events`の、起動前との差分 |
| swap | `memory.swap.peak` | cap sliceの`memory.swap.peak`=0 |
| memoryの上限 | `memory.peak`≦`MemoryMax` | cap sliceの`memory.peak`≦2 GiB。`MemoryMax`はkernelが強制し、到達すれば上の差分に出る |
| 実効上限 | 各limitのfile | service内の開始前の照合と、`systemctl show`の実効設定 |
| CPU | `cpu.stat` | `CPUUsageNSec`（systemdが削除の前に保存する） |
| 残process | `cgroup.procs` | cgroupの消滅、または空 |
| 同一性 | `ControlGroup`の一致 | 同じ値、またはcgroupの消滅を確認できた場合だけ空を許す。`InvocationID`の一致は必須 |

- cap sliceの計数の差分は、「不明」（`memory_events_unknown`：欠損・減少）と「非ゼロ」（`memory_events_nonzero`）を別の理由にする。不明は全probeでFAIL、非ゼロは`oom`だけに許す。
- 「消滅」は、開始時のpathの`stat`がENOENTの場合だけ。権限・I/Oエラーやdirectory以外は不明として扱い、受理も回収確認も成立しない。
- cap sliceの`memory.events`に配下のイベントが集計されることが前提になる。cgroup v2が`memory_localevents`付きでmountされていると集計されない。対象のUbuntu-24.04のmount optionは`rw,nosuid,nodev,noexec,relatime,nsdelegate`で、付いていない（2026-12-22に`/proc/mounts`で確認。実際のOOMでの集計は、4回目のrehearsalの`oom`で確認した）。

- serviceのmemory peakは診断値になった。service内の最後の記録（`launch.resources`）と、外側の標本の最大値（`outer.service_memory_peak_sampled`）を残す。終了直前の値は取りこぼしうる。
- 最後のprocessが消えてから、systemdが終了状態を記録するまでには短い間がある。`start`は、serviceの終了を外側で検出した時点から5秒を期限に、0.1秒間隔で`systemctl show`を読み直す（受理の30秒の枠内）。最初の読取りも、待ちも、以後の読取りも残り時間で制限し、返った時点でもう一度期限を見る。期限までに終了状態が得られなければ`end_state_late`でINVALIDになり、どのprobeもこれを許さない。`systemctl`の打切りは最短1秒なので、最後の呼出しが期限を最大1秒ほど過ぎて返ることはあるが、その値は採用しない。
- `acceptance.json`のschemaは`/2`。`cgroup`は終了後の状態（`exists`・`procs`・`populated`）に変わり、`slice_memory_events`を加えた。

全10 probeの期待条件を、systemd v255のソースと照合した（実機では動かしていない）。`tests`の`test_every_probe_meets_its_expectation_with_a_released_cgroup`が、cgroupが消えた状態での期待条件を固定する。

| probe | systemdの終了状態 | 受理の理由（許すもの） |
|---|---|---|
| normal・hold・isolation | `exited`、success | なし |
| preflight_stop・late_deadline | `failed`、exit-code | 終了状態の理由、`records:launch_not_pass` |
| late_exit | `exited`、success | `main_runtime_over_limit`、`service_wall_over_limit` |
| runtime_timeout | `failed`、timeout | 終了状態の理由、recordの途中切断 |
| launcher_kill | `failed`、signal 9 | 同上 |
| oom | `failed`、oom-kill（またはsignal 9） | 同上と、`memory_events_nonzero` |
| stdout_fsize | `failed`、exit-code | 終了状態の理由、recordの途中切断 |

- killされる4つ（runtime_timeout・launcher_kill・oom・stdout_fsize）には、ほかに`timestamps_unreadable`と`stdout_unreadable_or_over`も許す（従来どおり）。

- `oom`の期待条件を1点直した。kernelは`memory.events`の通知を約10 ms間引くので、systemdがlauncherの終了を先に処理すると、`Result`は`oom-kill`ではなく`signal`になる。cap sliceの`oom_kill`の差分が1以上であることを必須とし、`Result`は`oom-kill`、または`signal`かつstatus 9を認める。
- `oom`で、service内の監視（0.5秒間隔）が上限到達をkillより先に見つけると、launcherが自分で止まり、probeはFAILになる。可能性は低いが、ソースだけでは否定できない。その場合も条件を緩めず、FAILとして報告する。
- 差分はprobeごとに取るので、`oom`の計数は後のprobeに影響しない。

## 合成rehearsal 4回目の結果（#647 comment 7953919744）への対応

10 probeのうち9つが期待どおりだった。実際のOOMのcap sliceへの集計と、`isolation`の全検査も成立した。最後の`stdout_fsize`だけが不成立だった。

- 原因：stdoutが上限に達した後、Pythonが終了時にstdoutをもう一度flushして失敗した。その警告文がstderrのmarkerの後に加わり、終了コードも2から120に変わった。受理は、stderrの全体がmarkerと一致する場合だけ認める。
- 対応：最後の記録を書けなかった場合に限り、終了の直前にstdoutの出力先を`/dev/null`に切り替える。書込み済みの内容は変わらない。記録の欠損は従来どおりINVALIDになる。受理の条件と上限値は変えていない。
- 試験：実際の子プロセスに`RLIMIT_FSIZE`をかけ、終了後のstdout・stderr・終了コードを確かめる。以前の試験は、markerだけのstderrを前提にしていたため、この動作を検出できなかった。
