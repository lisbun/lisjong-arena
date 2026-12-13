# RiichiLab development profile

`lisjong-dev` is the development RiichiLab execution identity owned by Arena.

A profile is an execution namespace. Neither Stable nor Development designates a live deployment. Before ranked participation, verify the installed pins, profile, resolved Policy and configuration, protocol compatibility, publication terms and explicit authorization. A pinned consumer such as Play can resolve the same name differently. See [Project #84](https://github.com/lisbun/lisjong-project/issues/84).

## Policy mapping at this revision

As of Issue #571, the RiichiLab serving mappings are:

```text
profile             lisjong-dev
credential source   LISJONG_DEV_BOT_TOKEN
runtime namespace   lisjong-dev
Policy              RiichiResponsePlacementAwareSpeedCallPolicy
parameters          push_minimum_dora=1, push_minimum_live_wall=24, fold_maximum_dora=1
role                Heuristic Development (RR, lisjong #387)

profile             lisjong-baseline
credential source   LISJONG_BASELINE_BOT_TOKEN
runtime namespace   lisjong-baseline
Policy              PlacementAwareSpeedCallPolicy
role                Heuristic Stable
```

The two profiles have separate credentials and runtime namespaces. From Issue #402 until #571 both selected `PlacementAwareSpeedCallPolicy`, so earlier `lisjong-dev` records and ratings are not RR results. A record's class name does not show the RR parameters: they follow from its Arena revision and profile, and the AWS bootstrap checks them before it fetches a credential. Production profile `lisjong` maps to `MinimalPolicy`. Verify the actual deployed revision separately.

The `lisjong-dev` profile is shared by the first-party validation and ranked entry points, so both use the same current Policy mapping:

```powershell
python -m lisjong_arena.riichilab.validation --profile lisjong-dev
python -m lisjong_arena.riichilab.ranked --profile lisjong-dev
```

The startup summary derives the Policy label from the actual Policy instance. A ranked run should therefore report:

```text
profile: lisjong-dev
policy: RiichiResponsePlacementAwareSpeedCallPolicy
mode: ranked
```

## One-hanchan observation and acquisition smoke

For a one-off live RiichiLab smoke with durable acquisition:

```powershell
python -m lisjong_arena.riichilab.ranked `
  --profile lisjong-dev `
  --record-dir C:\Dev\lisjong-artifacts\riichilab
```

The existing ranked CLI remains a one-game primitive: one connection, one ranked hanchan, then return after `end_game`. This profile change does not add retry, reconnect, or automatic requeue.

During the game, use the RiichiLab game viewer to confirm that the live game can be observed. After completion, confirm that the durable record was published and can be strict-read.

A completed record should preserve the execution identity in provenance:

```text
profile_identity = lisjong-dev
policy_identity  = RiichiResponsePlacementAwareSpeedCallPolicy
```

The durable record is the information visible to lisjong during the game. It is not an omniscient server log and does not provide opponents' concealed hands, the wall, or future draws as ground truth.

## Interpretation boundary

This configuration does not identify an exact Stable build. A live run does not by itself establish:

- hanchan superiority,
- RiichiLab superiority,
- universal superiority,
- production `lisjong` default status.

The first live run should be treated as a connectivity, observation, and data-acquisition smoke rather than a strength evaluation.
