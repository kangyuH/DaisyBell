# Task conversations

A person can work on a task across several devices and keep distinct conversations.

## Language

**Device**:
An execution environment with its own storage and available agents.
_Avoid_: Project, dispatcher

**Runner**:
The representative of a **device** that accepts authorized work and reports its outcome. A runner can be available while no **turn** is active.
_Avoid_: Task session, dispatcher

**Project binding**:
A project's choice of working directory on one **device**. A project may suggest a default device and agent.
_Avoid_: Task workspace

**Task workspace**:
The private working files shared by all **task sessions** for one task on one **device**.
_Avoid_: Wiki library, project directory

**External read-only**:
A property of a **task workspace** that protects mounted directories from writes while keeping the workspace writable.
_Avoid_: Read-only conversation

**Task session**:
A continuing conversation attached to one **task workspace**, with its own history.
_Avoid_: Agent process, source reference

**Turn**:
One instruction in a **task session** and the work it triggers, ending in completion, interruption or failure.
_Avoid_: Dispatch run

**Source reference**:
An attribution to an existing conversation. It establishes provenance only.
_Avoid_: Managed session
