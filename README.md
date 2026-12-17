# Independent Agent V1.3.6

Experimental local desktop automation engine for macOS 15+ on Apple Silicon, with Swift native execution, GUI, Core ML vision and an MCP stdio bridge.

**Release:** [v1.3.6 (public preview)](https://github.com/980783067/Independent-Agent/releases/tag/v1.3.6)

## Build from source

Requirements: Apple Silicon Mac, macOS 15 or newer, Xcode or compatible Apple developer tools with Swift and the Core ML compiler, Git and Python 3.

```sh
git clone --branch v1.3.6 https://github.com/980783067/Independent-Agent.git
cd Independent-Agent
./build.sh
PYTHONPATH="$PWD/bridge" python3 -m unittest discover -s tests -p test_task_plans.py
```

The build produces `build/IndependentAgent` and `build/IndependentAgentWorker`.

## Download and compile the vision model

The model is distributed separately from source. Download it from the release above.

```sh
mkdir -p build/model-input build/model-compiled
curl -fL https://github.com/980783067/Independent-Agent/releases/download/v1.3.6/Independent-Agent-v1.3.6-model-candidate.zip -o build/model.zip
echo "6b4597c2d1087ac897b383db740e5e4d7ee971caf410577a748b19227c9fc44d  build/model.zip" | shasum -a 256 -c -
unzip -q build/model.zip -d build/model-input
xcrun coremlcompiler compile build/model-input/IconDetectV3.mlpackage build/model-compiled
```

The compiled package is `build/model-compiled/IconDetectV3.mlmodelc`. The deployed native Worker application expects its model under `Contents/Resources/IconDetectV3.mlmodelc`. This source preview does not yet provide a validated app bundle installer or complete clean-machine integration instructions. Compilation alone does not establish that all desktop actions are operational.

## Security and permissions

Use only trusted local MCP clients. Filesystem and shell operations are powerful. Do not expose the service directly to the Internet. Grant macOS Accessibility and Screen Recording permissions explicitly when needed. The private standby binding is restricted to loopback. No personal tokens or machine-specific configuration are distributed.

## Validation and license

Anonymous source cloning, native Swift and GUI compilation, MCP initialization, local token rejection and acceptance, and ten task-validation tests have passed on an Apple Silicon Mac. Full desktop installation, end-to-end input testing and clean-machine validation remain pending.

Project source: MIT license. The detector is derived from Microsoft OmniParser v2.0; its license and pinned upstream provenance accompany the model archive and are also recorded in `models/`.
