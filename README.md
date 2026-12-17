# Independent Agent V1.3.6 release candidate
Apple Silicon; macOS 15+; build with ./build.sh.
Native daemon, GUI and MCP stdio source. Private standby binding restricted to loopback.
Model: separate IconDetectV3 CoreML package; see Microsoft MIT license and provenance.
Compile model: xcrun coremlcompiler compile IconDetectV3.mlpackage build/
Security: trusted local MCP clients only; shell/filesystem access is powerful. Never expose service to the public Internet.
Full GUI input and installer validation pending.
