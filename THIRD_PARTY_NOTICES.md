<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Third-party notices

AX Launchpad is licensed under Apache-2.0 (see `LICENSE`). The web control plane bundled in the
Python package (`src/axlaunchpad/web_dist/`) includes minified code from the following packages, each
under the MIT License reproduced below. Python dependencies are installed separately and keep their
own licences; they are not redistributed in this repository.

| Package | Version | Licence | Copyright |
|---|---|---|---|
| react | 19.3.1 | MIT | Copyright (c) Meta Platforms, Inc. and affiliates. |
| react-dom | 19.3.1 | MIT | Copyright (c) Meta Platforms, Inc. and affiliates. |
| scheduler | 0.28.0 | MIT | Copyright (c) Meta Platforms, Inc. and affiliates. |
| react-router, react-router-dom | 7.18.8 | MIT | Copyright (c) React Training LLC 2015-2019; Copyright (c) Remix Software Inc. 2020-2021; Copyright (c) Shopify Inc. 2022-2023 |
| cookie | 1.1.1 | MIT | Copyright (c) 2012-2014 Roman Shtylman; Copyright (c) 2015 Douglas Christopher Wilson |
| set-cookie-parser | 2.7.3 | MIT | Copyright (c) 2015 Nathan Friedly |

When you update `web/package-lock.json`, regenerate this list (for example with
`npx license-checker --production --summary` in `web/`).

## MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
associated documentation files (the "Software"), to deal in the Software without restriction,
including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so,
subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial
portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT
LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN
NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE
SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
