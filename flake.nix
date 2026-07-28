{
  description = "masterful-gestures — mouse button + move → 3-finger touchpad swipe";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }: {
    nixosModules.default = import ./module.nix self;
    nixosModules.masterful-gestures = import ./module.nix self;
  };
}
