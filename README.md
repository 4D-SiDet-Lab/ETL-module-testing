# ETL Module Testing

Software for testing LGAD modules for the CMS Endcap Timing Layer (ETL) for test stands at FNAL and MIT.

The laser tests are in [measurements/laser/](measurements/laser/README.md). All other measurements are in `module_test_sw`.

## Getting started

This repo includes [module_test_sw](https://gitlab.cern.ch/cms-etl-electronics/module_test_sw) as a submodule, so clone it with:

```bash
git clone --recurse-submodules https://github.com/4D-SiDet-Lab/ETL-module-testing.git
```

If you already cloned without submodules:

```bash
git submodule update --init --recursive
```

See the `module_test_sw` documentation for setup and usage.
