# Automadin

Build repeatable automation for websites, Android devices, and Windows
applications without turning every task into a programming project.

Automadin combines a visual flow editor with target-aware commands, reusable
values, visual recognition, scheduling, and detailed run feedback. You keep the
flow: Automadin handles connecting to the selected target and executing each
step in order.

## Choose where to begin

- **New user:** [Install and complete first setup](user-guide/installation.md),
  then [create your first flow](user-guide/first-flow.md).
- **Already building:** Learn the [flow editor](user-guide/building-flows.md),
  [typed values and control flow](user-guide/values-and-control-flow.md), or
  [images and screen text](user-guide/images-and-screen-text.md). For moving or
  rotating game objects, use [guided visual targets](user-guide/visual-targets.md).
- **Ready to operate flows:** Use [saved run setups and schedules](user-guide/run-setups-and-schedules.md).
- **Looking for one command:** Open the generated [command reference](user-guide/reference/commands.md).
- **Contributing:** Start with the [project overview](project-overview.md).

## Capabilities at a glance

| Area | Examples |
| --- | --- |
| Browser | Navigate, locate and click elements, fill forms, manage tabs, extract text, assert page state |
| Android | Tap, swipe, type, press keys, install or launch apps, open activities and deep links |
| Windows | Reacquire or launch an application, click, drag, type, scroll, use image-relative actions |
| Visual automation | Capture screenshots, teach moving or rotating targets, match template images, read text and numbers |
| Flow logic | Conditions, loops, switch/case, subflows, inputs, variables, outputs, hooks, error policies |
| Operations | Saved run setups, input overrides, schedules, history, notifications, backups and diagnostics |

Automadin is a Windows x64 desktop application. Features that depend on browsers,
ADB, OCR, or notifications require their corresponding runtime or account setup.
The in-app **Setup center** is the authoritative readiness check for the current
computer.

!!! note "Documentation scope"

    The user guide describes the current release and uses synthetic example data.
    Architecture, persistence, and build documents are maintained separately for
    contributors.
