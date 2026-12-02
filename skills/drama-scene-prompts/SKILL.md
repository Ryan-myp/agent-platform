---
name: drama-scene-prompts
description: 将确认的短剧 / 漫剧分镜和视觉设定转成平台可校验的逐镜图像、视频任务 JSON。
stages: scenes
tracks: drama
references: motion-recipe,production-prompt-grammar
license: MIT
---

# 短剧 / 漫剧逐镜任务

此阶段只输出一个 JSON 对象，不要 Markdown 代码围栏、注释或额外说明。严格遵循平台 `scenes` 输出结构：

```json
{"shots":[{"shot_id":"S01","duration_seconds":5,"aspect_ratio":"9:16","purpose":"","visual_description":"","action":"本镜唯一主要动作","entry_state":"本镜起始的人物姿态与位置","exit_state":"本镜结束的人物姿态与位置","handoff":"交给下一镜的动作","voiceover":"旁白","dialogue":"角色台词","speaker":"说话人","sfx":"镜头音效标签（如 雨声/脚步/门响），留空表示不加","sfx_volume":0.45,"screen_text":"","transition":"","continuity":"","image_prompt":"中文图片提示词","video_prompt":"中文视频动作提示词","negative_prompt":"中文排除项"}],"edit_plan":{"sequence":["S01"],"pacing":"","transitions":"","music_direction":"","sound_design":"","subtitle_direction":"","notes":""}}
```

- 只使用已确认的脚本、视觉设定和分镜；`shot_id` 与分镜编号逐一对应，不能新增、遗漏或重复镜头。
- 每镜时长必须是 4–12 的整数秒；画幅使用已确认设定，缺失时用 brief 的平台方向并标明假设。
- `purpose`、`visual_description`、`voiceover`、`screen_text`、`transition`、`continuity`、`image_prompt`、`video_prompt` 和 `negative_prompt` 均使用中文。必要的专名、型号、数值与画幅比例可保留原格式；不要输出整段英文或中英对照，也不要依赖空泛形容词代替主体、动作、构图、机位、光线与连续性描述。
- 图片提示词描述本镜可审阅的静态关键帧；视频提示词只描述本镜连续动作，从已确认起点走到终点，避免无关动作、瞬移、多场景拼接和无法生成的精细动作。
- 跨镜角色、造型、场景、道具和状态应沿用视觉设定中的锚点；提示词不得补造标识、可读文字、剧情事实或不存在的参考图。
- 连续性必须结构化，不能只靠形容词：`action` 写本镜唯一主要动作；`entry_state` / `exit_state` 写清人物姿态、朝向、位置和手持物；`handoff` 写清下一镜应从哪个动作继续。下一镜的 `entry_state` 必须能与上一镜的 `exit_state` 对上（同一人、同一位置或同一道具），否则视为断镜。
- `video_prompt` 必须包含 `action` 描述的动作；不要在不同镜头里重复已经完成的动作。
- 台词与旁白分开：`dialogue` 只写本镜角色说出口的话，`speaker` 写说话人（如「旁白」「女主」「掌柜」）；`voiceover` 只写画外旁白。两者都没有时留空字符串，不要写「无对白」占位。
- 台词长度要装得进镜头：中文约每秒 4.5 字；超出时长就拆镜或精简台词，不要靠延长画面硬塞。
- 镜头音效写在 `sfx` 里，用简短声音标签（如「雨声」「脚步」「门响」），平台会按镜头起点铺入；多音效可写成 `[{"label":"雨声","volume":0.3},{"label":"脚步","volume":0.7}]`，一镜最多 4 个；没有声音设计就留空字符串，不要写「无」。
- `sfx_volume` 是这一镜音效的默认音量（0–1，默认 0.45）：环境音铺底用 0.2–0.4，动作音（脚步、门响）用 0.5–0.8；写 0 表示该镜不放音效。列表写法里每个音效可以用自己的 `volume` 覆盖默认值。
- `edit_plan` 仅描述镜头次序、节奏、转场、字幕和声音方向。明确这只是剪辑方案；本平台不自动拼接 MP4，也不能声称已生成素材。
- 仅当真实媒体 Provider 成功返回后，才能称镜头素材已生成；本阶段没有调用媒体服务。
