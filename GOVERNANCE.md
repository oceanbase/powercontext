# PowerContext Governance

PowerContext is an open source project in the [OceanBase](https://github.com/oceanbase) organization. It preserves
decisions, constraints, progress, and evidence so that people and agents can continue work after a handoff.

This document describes project roles, how decisions are made, and how contributors can participate. It applies to the
PowerContext repository and project collaboration spaces managed by its maintainers. For development setup, coding
standards, and submission instructions, see the
[contributing guide](https://github.com/oceanbase/powercontext/blob/master/CONTRIBUTING.md).

## Governance principles

- Participation is open to individuals, companies, and research institutions. Contributions include code, documentation,
  tests, design discussions, user support, and tool integrations.
- Roles and permissions are based on sustained contributions, sound judgment, and constructive collaboration.
  Organizational affiliation, commercial partnerships, and sponsorship do not automatically grant authority over project
  decisions.
- Technical proposals and governance decisions are recorded in GitHub issues, pull requests, RFCs, or meeting notes,
  together with their rationale.
- Reviews consider user needs, technical quality, compatibility, ongoing maintenance costs, and the impact on existing
  users.
- The project seeks consensus through discussion.

## Governance structure and roles

The Project Management Committee (PMC) is responsible for project direction and governance. Maintainers handle ongoing
development, reviews, and releases.

| Role        | Responsibilities and permissions                                                                                                          |
| ----------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| Contributor | Contributes code, documentation, and tests; reports issues; and participates in discussions, reviews, and community support.              |
| Reviewer    | Regularly reviews changes in their assigned area and may approve them. Only authorized Maintainers merge approved changes.                                |
| Committer | Reviews changes in an appointed scope; this role does not grant merge authority. |
| Active Committer | Serves as a module owner, coordinating issues, reviews, tests, documentation and release assistance. |
| Maintainer  | Maintains the project or assigned modules, manages issues, merges pull requests, coordinates releases, and appoints or removes Reviewers. |
| PMC         | Sets project direction, reviews governance policies, resolves major disputes, and appoints or removes Maintainers.                        |

### Committer and Active Committer

A Committer is a contributor appointed to review changes within a recorded scope. Only Maintainers may merge PRs;
a Committer or Active Committer must also hold a Maintainer appointment to merge. A module owner is an **Active Committer** who additionally accepts ongoing issue discussion, technical
coordination, review follow-through, tests, documentation and release assistance. Active is a maintenance responsibility,
not a count of commits or a requirement to be continuously online. These roles do not automatically grant repository
administration, branch-protection changes or release permissions. Existing Reviewer and Maintainer appointments remain
valid; a Maintainer may also serve as an Active Committer.

Each staffed module has owners serving as equal Active Committers. They share authority and responsibility for
requirements, technical decisions and review. Name one owner to lead each issue or PR; other owners support the work.
The module team provides a substantive response to requirement issues on GitHub within 72 elapsed hours through the
lead owner or a recorded delegate. OceanBase community contacts separately coordinate coverage and fallback; that
responsibility grants no additional technical decision authority. The team remains responsible for response coverage. See the [module register](MAINTAINERS.md) and
[issue and PR policy](docs/en/development/issue-pr-policy.md) ([中文](docs/zh/development/issue-pr-policy.md)) for boundaries,
response targets, escalation and delivery responsibilities. Issues must be sufficiently discussed and accepted before
setting an Assignee or assigning implementation work. Before that, name a discussion contact in a comment or description.
Empty roster entries confer no appointment or permissions.

### Review committee

The PMC designates the review committee's members and coordination scope in a public appointment record linked from
the module register. It coordinates cross-module reviews, backlog escalation and disputed review requirements, and
advises on appointments. It does not replace the PMC's governance authority or grant merge/release permissions. Until
such a committee is designated, Maintainers perform coordination and refer unresolved matters to the PMC. Members
involved in a dispute recuse themselves from deciding the appeal.

Anyone may participate in reviews. Only an owner of an affected module may submit or cancel a blocking review,
with reasons recorded publicly. Other reviewers provide comments or approvals and ask the owner to assess potential
blockers. Only Maintainers may merge; approval and merge permissions are documented in the appointment record.

### PMC responsibilities

The PMC consists of core contributors with a sustained record of involvement in the project. Its responsibilities are to:

- Set development priorities based on user needs and maintenance capacity.
- Review governance policies, define module team responsibilities, and decide on Maintainer appointments and removals.
- Resolve major technical disagreements, community disputes, and appeals, and record decisions and their rationale.
- Support contributor growth and collaboration with other projects and organizations.

The PMC makes decisions collectively through discussion. PMC members may also serve as Maintainers. Permissions to merge
code and publish releases are granted separately according to each appointed role's scope of responsibility.

### Maintainer responsibilities

- Handle issues, review code and designs, and coordinate development.
- Maintain code, tests, and documentation. Check compatibility, validate and publish releases, and document upgrade
  requirements.
- Help contributors get involved, assess Reviewer nominations, and recommend Maintainer candidates to the PMC.
- Facilitate regular discussions, record important conclusions, and refer unresolved disagreements to the PMC.

Establishing a module maintenance team requires a public proposal identifying its members and responsibilities, subject
to PMC approval. These teams handle routine work within their assigned scope. Changes affecting public interfaces,
behavior across modules, or governance follow the project's standard processes.

## Decision making

### Routine changes

Bug fixes, documentation updates, and improvements with a clear scope use the pull request process. Before merging,
changes must pass the required checks and receive approval from at least one authorized Reviewer, Committer or Maintainer
responsible for the relevant area. Authors cannot approve their own changes. Only a Maintainer with explicit
merge permission for the scope merges the change.

Maintainers may require review by contributors with expertise in each affected area for changes that span modules,
affect compatibility, or carry greater risk. They should explain their reasons for declining suggestions or closing
proposals.

### Substantial technical changes

New public APIs, changes to persisted formats or handoff semantics, removal of released features, and changes to core
architecture should follow the [RFC process](https://github.com/oceanbase/powercontext/blob/master/docs/en/rfcs/README.md).

An RFC should describe the problem, objectives, proposed design, alternatives, and effects on existing users and
implementations. Once feedback has been addressed and consensus has been reached, a Maintainer records the decision and
merges the RFC. Matters affecting overall project direction and unresolved disagreements across modules must be referred
to the PMC for a decision before the RFC is merged.

A merged RFC records an accepted design. Implementation plans, priority, and release timing are determined separately.

## Contributor roles and appointments

### Becoming a Committer or Active Committer

A module owner may nominate a contributor for Committer permissions. Contributors may also nominate themselves with
an existing Maintainer sponsoring the proposal. Record the candidate's consent, contributions, review and collaboration
evidence, proposed scope, requested permissions and willingness to maintain tests and documentation in a public issue
or discussion. Submission counts alone are insufficient. The review committee recommends a disposition; the PMC
collectively approves or declines the appointment with reasons. Without a designated committee, Maintainers prepare
the recommendation for the PMC.

An Active Committer appointment additionally records the module owner position, availability, fallback and handoff
arrangements. A Committer appointment alone does not assign module ownership. Following approval, a repository
administrator grants only the approved permissions, and Maintainers update `MAINTAINERS.md` and applicable
`.github/CODEOWNERS` paths. Nomination is not unilateral permission to grant access.

Owners may take leave, reduce scope or step down without explaining private circumstances. Record a consenting delegate
or transition plan. Maintainers arrange coverage for unexpected absence. Sustained response gaps prompt a capacity
review, not sanctions based on activity counts. The PMC confirms permanent appointment or permission changes, and an
administrator applies them. An owner may step down immediately; coverage does not depend on postponing their departure.

### Becoming a Reviewer

Contributors may nominate themselves for a Reviewer role if they contribute regularly in an area, understand project
conventions, and provide reliable reviews. A Maintainer may also nominate a contributor. Nominations should describe
relevant contributions and the proposed scope of responsibility and must have the candidate's consent.

Maintainers discuss nominations and decide on Reviewer appointments. They consider the quality of contributions,
knowledge of the relevant area, and collaboration skills. The number of submissions alone does not determine eligibility.

### Becoming a Maintainer

Contributors who consistently carry out review and maintenance work, help resolve design disagreements, and consider the
project's long-term needs may nominate themselves or be nominated by a Maintainer or PMC member. Candidates should
describe the work and scope they are willing to take on.

The PMC discusses nominations and decides on Maintainer appointments. Following approval, the roster is updated,
permissions are configured, and responsibilities are assigned.

### Becoming a PMC member

Core contributors may nominate themselves or be nominated by a Maintainer or PMC member. Candidates should have a
sustained record of contributions and be able to assess technical tradeoffs for the project as a whole. They should also
have earned trust through collaboration across modules, contributor support, or community governance.

A nomination should describe the candidate's relevant contributions, governance experience, and proposed responsibilities
and must have the candidate's consent. The current PMC discusses the nomination and decides on the appointment. The
roster is updated upon approval.

## Community participation and communication

Ways to get involved include reporting bugs, improving documentation and examples, strengthening tests, reviewing
designs, and building integrations with agents and tools.

| Channel                                                                                               | Purpose                                                              |
| ----------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| [GitHub Issues](https://github.com/oceanbase/powercontext/issues)                                     | Bug reports, feature requests, issue tracking, and role nominations. |
| [GitHub Pull Requests](https://github.com/oceanbase/powercontext/pulls)                               | Review of code, documentation, RFCs, and governance changes.         |
| [RFCs](https://github.com/oceanbase/powercontext/tree/master/docs/en/rfcs)                            | Design proposals and decision records.                               |
| [Meeting notes](https://github.com/oceanbase/powercontext/discussions?discussions_q=is%3Aopen+weekly) | Discussions, demos, decisions, and follow-up responsibilities.       |

Decisions reached in informal discussions or meetings should be recorded in the relevant issue, pull request, RFC, or
meeting notes and confirmed through the project's decision-making process.

Participants should respect different backgrounds and levels of experience, focus on the issues being discussed, and
avoid personal attacks, discrimination, and harassment. Anyone who disagrees with the handling of a community matter
may appeal to the PMC. Members not involved in the matter will review the appeal.

Contributors who use AI tools are responsible for understanding and verifying their submissions. They should disclose
their use of AI as required by the
[pull request template](https://github.com/oceanbase/powercontext/blob/master/.github/pull_request_template.md).

## Member roster and document maintenance

### PMC members

| GitHub account                               | Organization                              |
| -------------------------------------------- | ----------------------------------------- |
| [@yihong0618](https://github.com/yihong0618) | [Apache](https://github.com/apache)       |
| [@frostming](https://github.com/frostming)   | [PDM](https://github.com/pdm-project)     |
| [@frf12](https://github.com/frf12)           | [OceanBase](https://github.com/oceanbase) |
| [@AlexStocks](https://github.com/AlexStocks) | [Apache](https://github.com/apache)       |

### Maintainers

| GitHub account                       | Organization                              |
| ------------------------------------ | ----------------------------------------- |
| [@hidb4ai](https://github.com/hidb4ai) | [OceanBase](https://github.com/oceanbase) |
| [@PsiACE](https://github.com/PsiACE) | [OceanBase](https://github.com/oceanbase) |

### Maintaining the roster and this document

Merging [PR #2942](https://github.com/oceanbase/powercontext/pull/2942) into `master` constitutes approval of these
governance rules and the module appointments in `MAINTAINERS.md`. That roster requires no separate appointment decision.
Subsequent appointments and changes follow the processes in this document.

When a Reviewer, Committer or Active Committer appointment is approved, a Maintainer updates the roster to record the
member's GitHub account, role, scope of responsibility, and handoff arrangements.

Role appointments follow the processes described above. The PMC confirms the scope of authority for each role.
Maintainers keep the roster and access permissions up to date following approved appointments or role changes.

Changes to this document are proposed through pull requests that explain their rationale and impact. The PMC reviews
and approves each change before it is merged. Discussions and decisions are recorded on GitHub.

Module owner appointments, handoff arrangements, backup contacts and their decision links are recorded in
[MAINTAINERS.md](MAINTAINERS.md). This document remains authoritative for roles and permissions; the
[English](docs/en/development/issue-pr-policy.md) and [Chinese](docs/zh/development/issue-pr-policy.md) operational policy
must stay aligned. Changes to that policy's governance obligations also require PMC approval.
