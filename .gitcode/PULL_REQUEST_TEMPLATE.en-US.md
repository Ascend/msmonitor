# PR Merging Template

**Note: For items that are not involved according to the self-check, you can mark "Not involved" or directly select the check box. For special cases, add a text note. PRs that do not comply with the specifications are not allowed to be merged. (Backup) committers, take note.**

----

## 1. Change Description

- **Reason for the change:**  
- **Change content:**  

----

## 2. Function Verification

- [ ] **Function self-verification**
- [ ] **Screenshot of local self-verification cases**
- [ ] **Whether the smoke test passes** (Fill in the self-verification report of the group link. If the test fails, explain the reason: ____________________. For function code, proactively declare the addition of smoke tests.)

----

## 3. Branch Merging Requirements

- [ ] **Code merging** (Ensure that the latest code of the master branch is synchronized and merged into the poc branch and the pre-research branch. Also ensure that the code of the poc branch has been correctly merged into the pre-research branch.)

----

## 4. Code Review

- **Requirements:**
  - If more than 200 lines of code are merged, a review meeting with more than three people is required.
  - Review density ≥ 1 per 100 lines.
  - If the review defect density does not meet the requirement, provide an explanation.
  - Merging more than 1000 lines of code is not allowed in principle and requires filing for record.
- [ ] **Whether the code has been reviewed**
- [ ] **Whether UT test case protection is provided** (If not, explain the reason: ____________________)

- **Number of review comments: ____** (Fill in the total number of comments in this review. The number is used for the review before the commit is merged.)

----

## 5. Security Self-Check

### Python and C++

- [ ] **After an external interface is added, deleted, or changed, the documentation must be added, deleted, or changed accordingly. For the input parameter verification of a new interface, refer to the external input table.**
- [ ] **Private file operations are not allowed. Use the security functions of the common module.**
- [ ] **Delete temporary files after a task ends. Also ensure that no temporary files remain after a task fails.**
- [ ] **Verify out-of-bounds scenarios for array access and perform zero-division checks for division.**
- [ ] **Verify the recursion depth of recursive methods. Regular expressions must be checked for ReDoS.**
- [ ] **Fully verify the exceptions of interface inputs and return values.**
- [ ] **Log printing must not contain spelling or grammar errors or expose code details and sensitive information.**

### C++

- [ ] **Check whether a pointer is null before using it.**
- [ ] **Verify overflow and inversion in numerical computing.**
- [ ] **Memory leaks are not allowed. Release memory in exception scenarios.**
- [ ] **Type conversion must not cause data truncation.**
- [ ] **When you copy a string, the destination buffer must be at least 1 byte larger than the source buffer.**
- [ ] **When you copy memory, the destination buffer must not be smaller than the source buffer.**
- [ ] **Set a pointer to nullptr after the memory is released.**

----

## 6. Change Notification

- [ ] **Documentation modification**
- [ ] **Change notification (message notification + email notification)**

----
