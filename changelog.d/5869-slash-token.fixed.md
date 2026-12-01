- **A message starting with an npm scoped package name is no longer swallowed as a misaddressed @-mention.**
  A leading token such as `@protolabsai/ui@0.77.0` was treated as an attempt to address a
  delegate, so a request like "@protolabsai/ui@0.77.0 is published, please …" came back as
  "Unknown or unreachable delegate" instead of being acted on. An `@` token containing `/`
  is now never resolved as an address, and the console composer never offers such a name.
  First of two slices for #5869.
