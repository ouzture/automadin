# Guided visual targets

## Teach a moving Android target

1. In **Tools → Runtime Components**, install **FFmpeg Essentials** if the
   decoder is missing. Automadin can also use FFmpeg from PATH.
2. Add **Find and Click Visual Target** and choose **Create / edit / test**.
3. Connect the Android device and start the stream. Freeze a frame and draw
   the playfield and a tight box around the target.
4. Choose its movement. You can select downward, upward, left to right,
   right to left, or any direction.
5. Choose **Save and keep watching** to check which targets are followed and
   where the action would land.

## Click Along a Route

Use **Click Along a Route** when the click should land beyond a target.
Choose a fixed start or an image group, a pass-through image group or visual
target, and an ordered group of destination images. The command takes the first
destination that gives a qualifying path through the target.

Open **Preview** to see the start, tracked target, destination matches, and
the proposed click. Use **Destination search region** or **Color match** to
restrict eligible destination images. **Preview only** is on by default for
new route commands.

## Edit a saved burst profile

Older saved visual-target profiles that use capture bursts open in their
original editor. Use the steps below to edit one of those profiles.

1. Add **Find and Click Visual Target** to a flow.
2. In **Visual Target**, choose **Create / edit / test**.
3. Select the connected browser, Android device, or Windows application.
4. Choose **Capture 3-second burst**. Automadin keeps the short burst in
   memory while the teaching window is open.
5. Several captured frames appear together. Select one useful frame and drag a
   rectangle around the complete target once. Keep the rectangle tight and do
   not deliberately include background; Automadin adds a small display margin
   itself. Do not select only an inner detail unless that detail remains visible
   through every animation and rotation.
6. Choose **Use this target**. Automadin searches the whole burst automatically,
   marks what it found in every frame, and keeps a small set of useful,
   different appearances.
7. Review only frames marked **Needs review**. You can **Use this appearance**,
   **Correct outline**, or choose **This is not the target** for a look-alike.
   Frames marked **Found** do not need approval when they repeat an appearance
   Automadin already uses.
8. Choose **Add another 3-second burst** when the target has another rotation,
   animation, size, or background that the current burst did not cover.
9. Describe its expected rotation, size, appearance, and movement in plain
   language.

Use **Search the whole screen** when a moving target can cross most of the
surface. Choose a smaller area only when the target always remains there. Before
the fresh check, Automadin reports when the selected area excludes a learned
appearance instead of silently testing an impossible configuration.

Only approved target crops and masks are saved. Full teaching and test frames
are discarded when the window closes.

## Distinguish look-alikes

If another object is easy to confuse with the target, draw around it and choose
**Keep as look-alike to ignore**. During matching, rejected look-alikes appear
with a red outline. If two candidates remain plausible, Automadin waits and the
command follows its normal **On Error** policy instead of choosing one.

## Review what Automadin learned

The compact learned-appearance strip labels each retained thumbnail by capture
burst. Automadin uses every target appearance in this strip automatically.
Selecting a thumbnail only chooses which crop to inspect, remove, or edit; it
does not limit matching to that thumbnail.

Open **Optional: adjust the click point or target mask** only when needed. Select
a target thumbnail, then click the foreground where Automadin should act. The
crosshair must remain on the foreground in every saved appearance. At runtime
this point rotates and scales with the matched pose.

When new appearances are learned, Automadin keeps the current point if it is
valid in every foreground mask. Otherwise it automatically chooses the safest
normalized point shared by all appearances. If the masks have no foreground
point in common, the review page explains which corrective tools to use; this
is a normal teaching issue, not an application error.

If the automatic foreground outline misses part of the target or includes its
background, use **Paint missing foreground** or **Erase background**, then click
the thumbnail preview. These simple brush tools change only the approved crop;
they do not retain the full captured frame.

For predictable motion, **Lead a predictable moving target** can compensate for
a small amount of capture-to-click delay. Automadin falls back to the current
position when the motion evidence is not stable enough.

## Test with fresh evidence

Choose **Capture fresh test burst** before finishing. This burst is not added to
the profile automatically. Every learned appearance is checked against every
fresh frame; selecting a test frame only changes the large preview.

- Several test frames appear together so you can see where recognition worked,
  waited, rejected a look-alike, or found nothing.
- Green **Confirmed** frames contain a confirmed target.
- Amber **Needs confirmation** frames were possible or ambiguous and caused
  Automadin to wait.
- Red **Rejected look-alike** frames contain a rejected look-alike.
- The orange crosshair is the transformed safe click point.
- Select a frame to inspect its click point and recent movement path in the
  larger preview.

The result reports confirmed, pending, and rejected evidence. To retain a useful
new appearance, select its confirmed frame and choose **Add selected confirmed
frame as an example**. Only the selected confirmed frame can be promoted;
Automadin never substitutes another frame silently. Promotion is always
explicit. If no frame is confirmed, choose **Back to capture more examples**.
If the target rotated or changed size, use **Review rotation and size settings**
and make sure the description matches what appeared in the fresh burst.

## Use and manage profiles

Finish teaching, then select the saved target in **Find and Click Visual Target**. The
flow stores the target's stable identity, so renaming it or moving it to another
Library folder does not break the command.

Manage profiles under **Library → Visual targets**. A profile that is still used
by a flow cannot be deleted. Database exports and portable backups include the
profile and its approved examples automatically.

## Troubleshooting

- **Target absent:** add a burst containing the missing appearance and confirm
  that the search area includes it.
- **Target ambiguous:** add the look-alike as a negative example or teach more
  distinctive target poses.
- **Target lost:** use brief confirmation, widen the search area, or avoid lead
  mode when movement is erratic.
- **Unsafe click point:** choose a foreground point that remains valid across
  every retained thumbnail.
- **Processing budget exceeded:** retry with a tight complete-target selection;
  when appropriate, constrain the search area without excluding any place the
  target can actually appear.
