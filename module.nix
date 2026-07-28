self:
{ config, lib, pkgs, ... }:
let
  cfg = config.services.masterfulGestures;

  pythonEnv = pkgs.python3.withPackages (ps: [ ps.evdev ]);

  gestureBridgeBin = pkgs.writeShellApplication {
    name = "gesture-bridge";
    runtimeInputs = [ pythonEnv ];
    text = ''exec python3 ${./gesture-bridge.py} "$@"'';
  };
in
{
  options.services.masterfulGestures = {
    enable = lib.mkEnableOption "masterful gestures 3-finger touchpad emulator";

    trigger = lib.mkOption {
      type = lib.types.str;
      default = "BTN_FORWARD";
      description = "Mouse button to hold to activate gesture mode (evdev name, e.g. BTN_FORWARD, BTN_SIDE)";
    };

    mouse = lib.mkOption {
      type = lib.types.str;
      default = "MX Master";
      description = "Mouse device name fragment to auto-detect, or full /dev/input/eventX path";
    };

    sensitivity = lib.mkOption {
      type = lib.types.float;
      default = 1.0;
      description = "Mouse delta to touchpad delta multiplier (GNOME applies its own acceleration on top)";
    };

    user = lib.mkOption {
      type = lib.types.str;
      description = "User to run the service as";
    };
  };

  config = lib.mkIf cfg.enable {
    boot.kernelModules = [ "uinput" ];

    services.udev.extraRules = ''
      KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
    '';

    users.users.${cfg.user}.extraGroups = [ "input" ];

    systemd.services.masterful-gestures = {
      description = "masterful gestures 3-finger touchpad emulator";
      wantedBy = [ "graphical.target" ];
      after = [ "graphical.target" ];
      serviceConfig = {
        User = cfg.user;
        ExecStart = lib.escapeShellArgs ([
          "${gestureBridgeBin}/bin/gesture-bridge"
          "--trigger" cfg.trigger
          "--mouse" cfg.mouse
          "--sensitivity" (toString cfg.sensitivity)
        ]);
        Restart = "on-failure";
        RestartSec = "2s";
        SupplementaryGroups = "input";
      };
    };
  };
}
