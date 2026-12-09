{
  lib,
  python3Packages,
  fetchFromGitHub,
}:
let
  # Name and version come from pyproject.toml. The dependencies below must
  # match its lists; the build's runtime dependency check fails if a
  # dependency is missing or outside the declared bounds.
  pyproject = (lib.importTOML ./src/pyproject.toml).project;

  # Runs the ty type checker as part of pytest; not in nixpkgs.
  pytest-ty = python3Packages.buildPythonPackage rec {
    pname = "pytest-ty";
    version = "0.4.0";
    pyproject = true;

    src = fetchFromGitHub {
      owner = "boidolr";
      repo = "pytest-ty";
      tag = "v${version}";
      hash = "sha256-DF9hyUGjY7YhNrDMLSIcPPyPOPeeQ+R39adk652PZ5A=";
    };

    # ty reads PYTHONPATH, which in the Nix build puts the installed copy of
    # the package under test ahead of its sources. ty then takes that copy
    # for the package, and relative imports in the sources it checks no
    # longer resolve. Searching the project directory first avoids that.
    postPatch = ''
      substituteInPlace src/pytest_ty/plugin.py \
        --replace-fail \
          'command = [_ty_bin(), "check", "--output-format=gitlab"]' \
          'command = [_ty_bin(), "check", "--output-format=gitlab", "--extra-search-path", str(config.rootpath)]'
    '';

    build-system = with python3Packages; [ uv-build ];

    dependencies = with python3Packages; [
      pytest
      ty
    ];

    # Its pytest configuration adds `--cov pytest_ty`.
    nativeCheckInputs = with python3Packages; [
      pytestCheckHook
      pytest-cov
    ];

    pythonImportsCheck = [ "pytest_ty" ];

    meta = {
      description = "A pytest plugin to run the ty type checker";
      homepage = "https://github.com/boidolr/pytest-ty";
      license = lib.licenses.mit;
    };
  };
in
python3Packages.buildPythonPackage {
  pname = pyproject.name;
  inherit (pyproject) version;
  pyproject = true;

  src = ./src;

  build-system = with python3Packages; [ flit-core ];

  dependencies = with python3Packages; [
    aiosqlite
    click
    python-mpd2
  ];

  # The `dev` group of pyproject.toml, plus the hook that runs pytest.
  # pytest-ty is the one from the let block (let bindings take precedence
  # over `with`).
  nativeCheckInputs = with python3Packages; [
    pytestCheckHook
    pytest-cov
    pytest-ruff
    pytest-ty
  ];

  pythonImportsCheck = [ "mpd_jukebox" ];

  meta = {
    description = "MPD Jukebox";
    license = lib.licenses.mit;
    mainProgram = "mpd-jukebox";
    platforms = lib.platforms.all;
  };
}
