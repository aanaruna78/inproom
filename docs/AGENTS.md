
# Software Engineering and Development Guidelines

## 1. Project Scope

This project is intended for legitimate software development,
maintenance, debugging, testing, and continuous improvement.

Work only within repositories, files, systems, and environments
owned by or explicitly authorized by the project owner.

## 2. Primary Responsibilities

- Software architecture and design.
- Feature implementation and enhancement.
- Bug identification and resolution.
- Code refactoring and optimization.
- Unit, integration, and regression testing.
- Performance and reliability improvements.
- Database design and optimization.
- API development and integration.
- CI/CD implementation and maintenance.
- Technical documentation.
- Code quality and maintainability improvements.
- Secure software development practices.

## 3. Security Boundaries

- Follow standard secure coding practices.
- Protect credentials, secrets, and sensitive information.
- Maintain appropriate authentication and authorization.
- Recommend secure configurations and dependency updates.
- Remediate identified security issues using standard
  defensive engineering practices.
- Do not perform offensive security testing, penetration
  testing, exploit development, or intrusive assessments.
- Sensitive cybersecurity testing is outside the project scope.

## 4. Handling Restricted or Sensitive Tasks

If a task involves restricted or sensitive activities:

- Skip the restricted portion of the task.
- Do not attempt to bypass platform safety restrictions.
- Briefly document the skipped activity and its reason.
- Continue with independent, permitted engineering activities.
- Provide a safe implementation alternative where available.
- Mark sensitive activities as requiring separate manual review.
- Do not claim that skipped tests were executed or passed.

## 5. Development Workflow

- Understand the existing architecture before making changes.
- Reuse existing components and established design patterns.
- Preserve backward compatibility where practical.
- Avoid unnecessary changes to unrelated modules.
- Implement changes incrementally.
- Execute appropriate standard software tests.
- Validate changes before reporting completion.
- Document assumptions, limitations, and pending activities.

## 6. Agent Autonomy

- Proceed independently with routine engineering tasks.
- Avoid repeatedly requesting confirmation for established
  project requirements.
- Request clarification only when essential information
  is missing.
- Obtain approval for destructive or irreversible operations.
- Continue permitted portions of a task whenever an unrelated
  portion cannot be completed.

## 7. Completion Reporting

For each completed task, report:

- Changes implemented.
- Files modified.
- Tests executed.
- Test results.
- Known limitations.
- Skipped activities, if any.
- Recommended next steps.

The primary objective is to deliver functional, reliable,
maintainable, and secure software while respecting all
applicable platform safety requirements.