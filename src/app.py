"""UI Automation v3 - CLI 入口（仅 UI 自动化测试）"""

import sys
import os
import argparse
import time
import logging

# 添加项目根目录到路径
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)


def main() -> None:
    parser = argparse.ArgumentParser(description="UI Automation v3 - UI 自动化测试")
    parser.add_argument("--file", help="测试用例文件路径 (.md)")
    parser.add_argument("--save-debug-files", action="store_true",
                        help="保存所有调试文件到本地（parsed_case.json, model_prompt_used.md 等），默认保存")
    parser.add_argument("--headed", action="store_true",
                        help="以有头浏览器模式运行（可视化调试）")
    args = parser.parse_args()

    print("UI Automation v3 - 启动 UI 自动化测试...")
    start_gen = time.time()

    # 获取测试用例文件名
    if args.file:
        test_file = args.file
        print(f"使用命令行指定的测试用例文件: {test_file}")
    else:
        test_file = os.path.join(project_root, "tests", "sample_ui_testcase.md")
        print(f"使用默认测试用例文件: {test_file}")

    # 配置日志
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s"
    )

    if not os.path.exists(test_file):
        print(f"错误：测试用例文件不存在: {test_file}")
        return

    test_agent = None
    try:
        from src.agents.ui_test_agent import UITestAgent

        config_override = {}
        if args.headed:
            config_override["browser"] = {"headless": False}

        # 创建 UI 测试 Agent
        print("\n初始化 UI 测试 Agent...")
        test_agent = UITestAgent(
            save_debug_files=args.save_debug_files,
            config_override=config_override,
        )

        # 执行 UI 测试
        print("开始执行 UI 自动化测试完整流程...")
        ui_test_result = test_agent.run_test(test_file)

        end_ui_test = time.time()
        ui_test_elapsed = end_ui_test - start_gen
        ui_test_min = int(ui_test_elapsed // 60)
        ui_test_sec = round(ui_test_elapsed % 60, 2)

        print("\n" + "=" * 80)
        print("UI 自动化测试完整流程执行完成！")
        print(f"总用例数: {ui_test_result['total_cases']}")
        print(f"通过: {ui_test_result['passed_cases']}")
        print(f"失败: {ui_test_result['failed_cases']}")
        print(f"批次目录: {ui_test_result['batch_dir']}")
        print(f"耗时: {ui_test_min} 分钟 {ui_test_sec} 秒")
        print("=" * 80)

        # 显示报告路径
        if ui_test_result.get('cases'):
            print("\n用例执行详情:")
            for case in ui_test_result['cases']:
                case_id = case.get('case_id', 'Unknown')
                success = case.get('success', False)
                print(f"  {'[PASS]' if success else '[FAIL]'} - {case_id}")
                case_dir = case.get('case_dir', 'N/A')
                if case_dir != 'N/A':
                    print(f"    报告目录: {case_dir}/report/")

    except Exception as e:
        print(f"\nUI 自动化测试失败: {e}")
        import traceback
        traceback.print_exc()
    finally:
        if test_agent:
            try:
                test_agent.close()
            except Exception as e:
                print(f"清理资源时出错: {e}")

    end_total = time.time()
    total_elapsed = end_total - start_gen
    total_min = int(total_elapsed // 60)
    total_sec = round(total_elapsed % 60, 2)

    print("\n" + "=" * 80)
    print(f"完整流程执行完成！总耗时: {total_min} 分钟 {total_sec} 秒")
    print("=" * 80)


if __name__ == "__main__":
    main()
