{ lib, python3, glib, writeShellApplication, symlinkJoin }:
let
  pythonEnv = python3.withPackages (ps: [ ps.evdev ps.pygobject3 ]);
  command = name: flags: writeShellApplication {
    inherit name;
    runtimeInputs = [ pythonEnv ];
    text = ''
      export GI_TYPELIB_PATH="${lib.getLib glib}/lib/girepository-1.0''${GI_TYPELIB_PATH:+:$GI_TYPELIB_PATH}"
      exec python3 ${./gesture-bridge.py} ${flags} "$@"
    '';
  };
in symlinkJoin {
  name = "masterful-gestures";
  paths = [ (command "gesture-bridge" "") (command "mouse-predict" "--control") ];
  passthru.testPython = pythonEnv;
  meta = {
    description = "Mouse gestures and bounded predictive relative motion";
    mainProgram = "mouse-predict";
    platforms = lib.platforms.linux;
  };
}
