# Contributing

Thanks for looking. Short version:

## Bug reports

Open an issue with:

- Game version (release name or zip version)
- What you did, step by step
- What happened vs. what you expected
- A screenshot if it's visual
- Your save file if the bug is in your franchise (from `saves\`) — it makes
  bugs reproducible instead of guessable

## Mods

Mods don't need permission and don't need code — see
[docs/MODDING.md](docs/MODDING.md). Share your mod folder however you like;
it's yours. Don't bundle real league/team/network assets you don't have
the right to redistribute.

## Code

- Python 3.13, standard library first. The game core has no required
  third-party dependencies; PyInstaller/pywebview/kokoro-onnx are
  build/voice extras only.
- Run the tests in `tests/` before sending a change.
- Keep the league fictional: no real branding, names, or assets in the
  repo, and no copied broadcast catchphrases in show writing.
- Show writing rule: hosts can be wrong about opinions, never about facts.
  Every number spoken must come from the sim.
