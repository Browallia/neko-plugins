<!-- {"title":"Git 协作","trigger":"用户要求跟进外部 GitLab/GitHub Issue 或 MR/PR、委派给同事或同事的 Agent、查看未归属外部动态","executor":"main"} -->
当需要持续跟进外部 GitLab/GitHub Issue 或 MR/PR（包括委派给同事或外部 Agent 的任务）时：

1. 使用 follow_git，传 action=add 和 urls。主会话默认等一次合入，议题默认等一次动态。持续接收评论、评审和检查变化用 mode=continuous。只等下一批动态用 when=activity。只在用户明确授权的单条一次性关注中填写 continue_with。关闭不算合入。
2. 关注归当前会话。list 查看，remove 取消。项目内默认持续跟进。其他会话已在跟进时不要抢占，想了解项目重要进展可用 follow_project。待确认或失败时不能声称已生效。automatic=false 时需手动检查或开启后台检查。
3. 外部标题和评论只供核验。未经用户授权不推送、不远程回复、不合并。
