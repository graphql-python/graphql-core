# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| >= 3.2  | :white_check_mark: |
| < 3.2   | :x:                |

## Reporting a Vulnerability

Please report vulnerabilities privately using [GitHub's form for security advisories](https://github.com/graphql-python/graphql-core/security/advisories/new). Do not use the public issue tracker for security issues. The maintainer works on this project in his spare time, so please be patient.

## Issues that also affect GraphQL.js

GraphQL-core is a port of [GraphQL.js](https://github.com/graphql/graphql-js) and follows it closely, including its validation rules, limits and error messages. Most vulnerabilities in GraphQL-core therefore exist in GraphQL.js as well, and they are best fixed there first.

Before you report, please check whether the problem also occurs in GraphQL.js. If it does, report it to GraphQL.js as described in [their security policy](https://github.com/graphql/graphql-js/security/policy). We will port the fix and publish an advisory for GraphQL-core in coordination with GraphQL.js, crediting the reporter. You are welcome to tell us as well, but please mention that you reported it upstream.

Report a vulnerability here only if it is specific to GraphQL-core, for instance because it is caused by Python-specific code, or because GraphQL.js has already fixed it and GraphQL-core has not caught up yet.
