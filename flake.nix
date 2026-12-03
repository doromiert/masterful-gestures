{
  description = "masterful-gestures — mouse button + move → 3-finger touchpad swipe";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }: {
    packages.x86_64-linux.default = nixpkgs.legacyPackages.x86_64-linux.callPackage ./package.nix { };
    nixosModules.default = import ./module.nix self;
    nixosModules.masterful-gestures = import ./module.nix self;
  };
}
