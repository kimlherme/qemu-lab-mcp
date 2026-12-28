use rmcp::model::{CallToolResult, Content};
pub fn failure(name: &str) -> CallToolResult {
    CallToolResult::error(vec![Content::text(format!("Error executing tool {name}"))])
}
